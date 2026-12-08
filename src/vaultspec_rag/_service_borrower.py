"""Binding and releasing an external GPU borrower's hold on the service.

A borrower proves it still holds the machine-wide lease before the service
will act on its behalf, and the binding is cleared only by the resume that
ends the hold. Kept apart from the residency transition it authorises so that
"who asked" and "what happens" stay separable.
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from .gpu_borrow_lease import BorrowerLeaseStatus, borrower_lease_status
from .service_quiesce import (
    QuiesceSnapshot,
    QuiesceState,
    QuiesceTransition,
    ServiceQuiesceController,
)

if TYPE_CHECKING:
    import threading
    from pathlib import Path

logger = logging.getLogger("vaultspec_rag.service")


class BorrowerLeaseMixin:
    """Validates and tracks the borrower authorised to hold this service paused."""

    _borrower_capability: str | None
    _gpu_owner_anchor: Path | None
    _lock: threading.RLock
    _quiesce_controller: ServiceQuiesceController

    if TYPE_CHECKING:
        # Provided by the registry this mixes into.
        def resume_resources(
            self, *, timeout_seconds: float = ...
        ) -> QuiesceTransition: ...

    def quiesce_snapshot(self) -> QuiesceSnapshot:
        """Return the registry-owned controller's read-only lifecycle truth."""
        return self.published_quiesce_snapshot(self._quiesce_controller.snapshot())

    def published_quiesce_snapshot(self, snapshot: QuiesceSnapshot) -> QuiesceSnapshot:
        """Stamp borrower ownership onto one controller snapshot before it ships.

        The controller decides lifecycle state and the registry decides who owns
        the resulting hold, so neither half can answer an operator alone.  Every
        snapshot that leaves this process goes through here, including the one
        carried on a transition result: a route that rendered the controller's
        own snapshot would report an unowned hold on exactly the responses where
        ownership is the thing being reported.

        The binding is read without ``self._lock`` deliberately.  That lock is
        held across model construction, and the watcher reads a snapshot on its
        intake path, so acquiring it here would let a model load stall watcher
        handoff.  Reading one attribute is atomic, and the answer is a
        point-in-time observation either way: the controller half of this
        snapshot was already taken at a different instant.  The security-
        relevant comparison in :meth:`validate_borrower_lifecycle_request` still
        takes the lock, because deciding who may act is not an observation.
        """
        return replace(
            snapshot,
            borrower_bound=self._borrower_capability is not None,
        )

    def validate_borrower_lifecycle_request(
        self,
        capability: str | None,
        *,
        pause: bool,
    ) -> str | None:
        """Return one lease denial, or ``None`` for an authorized lifecycle call.

        A hold bound to one capability is closed to every other, with one
        exception: a pause whose own capability verifies against the live
        lease.  The lease is exclusive, so a different capability that holds it
        proves the bound borrower released it - it exited, crashed or let go -
        and the hold has no owner left whose undo it protects.  That is read
        from the lease and never from a recorded pid, which is not an identity
        and would leave an unreadable process to be guessed at.  Anything short
        of a verified live lease, a lease that cannot be observed included,
        stays a mismatch: protection is never shortened on an uncertain answer.
        A resume never inherits, because the borrower holding the lease has not
        paused for itself.
        """
        with self._lock:
            bound_capability = self._borrower_capability
        if bound_capability is not None:
            if capability is None:
                return None if pause else "borrower_lease_required"
            if not hmac.compare_digest(bound_capability, capability):
                if pause and self._borrower_lease_error(capability) is None:
                    return None
                return "borrower_lease_mismatch"
        if capability is None:
            return None
        return self._borrower_lease_error(capability)

    def borrower_hold_is_bound(self) -> bool:
        """Return whether a borrower, rather than an operator, owns the hold.

        Separate from :meth:`bind_borrower_capability` because the caller needs
        to tell an operator's own pause, which no borrower may take, from a hold
        that a borrower holds or held, before it decides whether an observed
        quiescence may be claimed at all.
        """
        with self._lock:
            return self._borrower_capability is not None

    def bind_borrower_capability(self, capability: str) -> bool:
        """Retain a verified borrower only after the registry is safely quiesced.

        The caller has already verified *capability* against the live lease
        through :meth:`validate_borrower_lifecycle_request`.  That is what makes
        replacing a different binding a takeover from a borrower that released
        the lease, and not a hijack of one that did not.
        """
        snapshot = self._quiesce_controller.snapshot()
        if (
            snapshot.state is not QuiesceState.QUIESCED
            or not snapshot.vram_released
            or not snapshot.safe_to_borrow_gpu
        ):
            return False
        with self._lock:
            self._borrower_capability = capability
        return True

    def lend_gpu_to_borrower(self, capability: str) -> bool:
        """Lend this service's GPU to the process holding *capability*'s lease.

        The service owns the GPU for as long as it runs, but it takes the
        anchor at its first model load, so a service whose models never loaded
        claims it here: lending is what lets the borrower and every process it
        starts load models while nothing else can, and it cannot be skipped
        because the service happens to hold nothing yet. The claim is
        torch-free. The loan is recorded on this registry's owner anchor, the
        machine's own unless the registry was given another. Returns whether
        the loan was recorded; a borrower whose loan was not must not be told
        the GPU is its to use.
        """
        from ._gpu_owner import GpuOwnedError, lend_gpu, require_gpu_ownership
        from .gpu_borrow_lease import borrower_lease_holder_pid

        borrower_pid = borrower_lease_holder_pid(capability)
        if borrower_pid is None:
            return False
        try:
            require_gpu_ownership(anchor=self._gpu_owner_anchor)
        except GpuOwnedError as exc:
            logger.warning("the GPU cannot be lent to the bound borrower: %s", exc)
            return False
        return lend_gpu(borrower_pid, anchor=self._gpu_owner_anchor)

    def clear_borrower_capability_after_resume(self, capability: str | None) -> None:
        """Clear a borrower binding only for its matching achieved resume."""
        if capability is None:
            return
        with self._lock:
            bound_capability = self._borrower_capability
            if bound_capability is not None and hmac.compare_digest(
                bound_capability,
                capability,
            ):
                self._borrower_capability = None

    def resume_lost_borrower_lease(self) -> QuiesceTransition | None:
        """Recover only a borrower-bound hold after its OS lock dies.

        The hold is the borrower's whether it is still quiesced or its own
        resume already failed in ``warming``. A borrower that dies after that
        failure leaves a hold no operator may release and no borrower is left
        to, so recovery retries the resume on its behalf rather than leaving
        admission closed until the service is restarted.
        """
        with self._lock:
            bound_capability = self._borrower_capability
        if bound_capability is None:
            return None
        snapshot = self._quiesce_controller.snapshot()
        if snapshot.state not in (QuiesceState.QUIESCED, QuiesceState.WARMING):
            return None
        lease_status = borrower_lease_status(bound_capability)
        if lease_status is BorrowerLeaseStatus.UNAVAILABLE:
            logger.warning(
                "GPU borrower lease is unavailable; retaining service quiescence"
            )
            return None
        if lease_status is not BorrowerLeaseStatus.NOT_HELD:
            return None
        transition = self.resume_resources()
        if transition.achieved:
            self.clear_borrower_capability_after_resume(bound_capability)
        return transition

    @staticmethod
    def _borrower_lease_error(capability: str) -> str | None:
        """Map one live borrower verification result to its lifecycle error."""
        match borrower_lease_status(capability):
            case BorrowerLeaseStatus.HELD:
                return None
            case BorrowerLeaseStatus.NOT_HELD:
                return "borrower_lease_not_held"
            case BorrowerLeaseStatus.CAPABILITY_INVALID:
                return "borrower_capability_invalid"
            case BorrowerLeaseStatus.UNAVAILABLE:
                return "borrower_lease_unavailable"
