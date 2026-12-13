import { Toaster } from "sonner";
import { useTheme } from "../theme";
import { STATUS_ICONS } from "./iconography";

export function ToastHost() {
  const { resolved } = useTheme();
  const WarningIcon = STATUS_ICONS.warning;
  const ErrorIcon = STATUS_ICONS.error;
  const HealthyIcon = STATUS_ICONS.healthy;
  const InfoIcon = STATUS_ICONS.info;

  return (
    <Toaster
      theme={resolved}
      position="bottom-right"
      closeButton
      duration={5000}
      visibleToasts={4}
      className="ui-toaster"
      icons={{
        warning: (
          <WarningIcon size="1.125rem" weight="fill" aria-hidden="true" />
        ),
        error: <ErrorIcon size="1.125rem" weight="fill" aria-hidden="true" />,
        success: (
          <HealthyIcon size="1.125rem" weight="fill" aria-hidden="true" />
        ),
        info: <InfoIcon size="1.125rem" weight="fill" aria-hidden="true" />,
      }}
      toastOptions={{
        classNames: {
          toast: "ui-toast",
          title: "ui-toast-title",
          description: "ui-toast-description",
          closeButton: "ui-toast-close",
          warning: "ui-toast--warning",
          error: "ui-toast--error",
          success: "ui-toast--success",
          info: "ui-toast--info",
        },
      }}
    />
  );
}
