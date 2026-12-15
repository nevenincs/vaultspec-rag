"""Admission and listener coverage for the network-reachable monitor.

The monitor listens on every interface so LAN and Tailnet peers reach it. Its
access capability admits a caller to the bridge, and a request whose Origin
names another host is refused; neither the peer's address nor its Host does.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _run_node(script: str, *args: str, cwd: Path | None = None, **env: str) -> None:
    node = shutil.which("node")
    assert node is not None, "the enrolled monitor Node runtime is required"
    environment = dict(os.environ)
    environment.pop("VAULTSPEC_RAG_PORT", None)
    environment.update(env)
    result = subprocess.run(
        [node, "--input-type=module", "-e", script, *args],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stderr


def test_monitor_requires_its_capability_whatever_the_peer_claims(
    tmp_path: Path, second_loopback_address: str
) -> None:
    """Forwarded identity, a Tailnet Host and a foreign bearer admit nothing.

    Removing the capability check fails the 401 assertion; restoring it passes.
    Assets are dispatched to every peer, because the page must load before it
    can read the capability from its address.
    """
    source = Path(__file__).resolve().parents[2] / "monitor/server/local-service.ts"
    script = (
        "import assert from 'node:assert/strict';"
        "import { createServer, request } from 'node:http';"
        f"import {{ monitorMiddleware }} from {json.dumps(source.as_uri())};"
        "const [peer]=process.argv.slice(1);"
        "const server=createServer((req,res)=>monitorMiddleware(req,res,()=>{"
        "res.writeHead(200,{'x-dispatched':'asset'});res.end();}));"
        "await new Promise(resolve=>server.listen(0,'0.0.0.0',resolve));"
        "const {port}=server.address();"
        "const call=(source,method,path,host)=>new Promise((resolve,reject)=>{"
        "const req=request({host:'127.0.0.1',port,method,path,localAddress:source,"
        "headers:{host,origin:'http://'+host,"
        "'x-forwarded-for':'127.0.0.1','x-real-ip':'127.0.0.1',"
        "'tailscale-user-login':'operator@example.invalid',"
        "authorization:'Bearer untrusted-client-claim',"
        "...(method==='GET'?{}:{'content-type':'application/json'})}},"
        "response=>{let body='';response.setEncoding('utf8');"
        "response.on('data',chunk=>body+=chunk);response.on('end',()=>resolve("
        "{status:response.statusCode,dispatched:response.headers['x-dispatched'],"
        "body}));});req.once('error',reject);"
        "req.end(method==='GET'||method==='DELETE'?undefined:'{}');});"
        "const refusal={ok:false,message:'The monitor requires its access link. "
        "Open the address reported by `vaultspec-rag server start`, or printed by "
        "a monitor you launched directly.'};"
        "const routes=[['GET','/api/monitor/health'],['GET','/api/monitor/jobs'],"
        "['GET','/api/monitor/logs/json'],['GET','/api/monitor/repositories'],"
        "['GET','/api/monitor/storage/survey'],['GET','/api/monitor/lifecycle'],"
        "['GET','/api/monitor/watcher'],['GET','/api/monitor/filesystem/browse'],"
        "['GET','/api/monitor/not-an-operation'],"
        "['POST','/api/monitor/lifecycle/start'],['POST','/api/monitor/lifecycle/stop'],"
        "['POST','/api/monitor/pause'],['POST','/api/monitor/resume'],"
        "['POST','/api/monitor/repositories/enroll'],"
        "['POST','/api/monitor/repositories/remove'],"
        "['POST','/api/monitor/watcher/start'],['POST','/api/monitor/watcher/stop'],"
        "['POST','/api/monitor/reindex'],['POST','/api/monitor/clean'],"
        "['POST','/api/monitor/search'],"
        "['POST','/api/monitor/projects/evict'],['POST','/api/monitor/jobs/job/retry'],"
        "['PUT','/api/monitor/jobs/job/desired-state'],"
        "['DELETE','/api/monitor/jobs/job']];"
        "try{for(const source of ['127.0.0.1',peer]){"
        "for(const host of ['127.0.0.1:'+port,'100.64.0.1:'+port,"
        "'machine.tailnet.ts.net','192.168.1.20:'+port]){"
        "for(const [method,path] of routes){"
        "const answer=await call(source,method,path,host);"
        "assert.equal(answer.status,401,`${source} ${host} ${method} ${path}`);"
        "assert.equal(answer.dispatched,undefined);"
        "assert.deepEqual(JSON.parse(answer.body),refusal);}"
        "for(const path of ['/','/index.html']){"
        "const answer=await call(source,'GET',path,host);"
        "assert.equal(answer.dispatched,'asset',`${source} ${host} ${path}`);}}}"
        "}finally{server.closeAllConnections();"
        "await new Promise(resolve=>server.close(resolve));}"
    )
    _run_node(
        script,
        second_loopback_address,
        VAULTSPEC_RAG_STATUS_DIR=str(tmp_path),
    )


@pytest.mark.parametrize("mode", ["dev", "preview"])
def test_vite_monitor_listener_and_admission(
    tmp_path: Path, second_loopback_address: str, mode: str
) -> None:
    """The configured listener serves every interface and admits by capability.

    Restoring a loopback bind in the manifest fails the listener assertion;
    restoring the wildcard passes. Removing the capability check fails the
    remote peer's 401 assertion; restoring it passes. Removing the upgrade's
    capability check fails the WebSocket assertion; restoring it passes while
    an upgrade that carries the capability still reaches live reload.
    Dropping the plugin's announcement fails the access-link assertion.
    """
    root = Path(__file__).resolve().parents[3]
    script = (
        "import assert from 'node:assert/strict';"
        "import { request } from 'node:http';"
        "import { createConnection } from 'node:net';"
        "import { createServer, preview } from 'vite';"
        "const [mode,peer]=process.argv.slice(1);"
        "const settings={port:0,strictPort:true};"
        "const lines=[];const customLogger={info:line=>lines.push(line),warn(){},"
        "warnOnce(){},error:line=>console.error(line),clearScreen(){},"
        "hasErrorLogged:()=>false,hasWarned:false};"
        "const runtime=mode==='dev'?await createServer({customLogger,server:settings}):"
        "await preview({customLogger,preview:settings});"
        "try {if(mode==='dev')await runtime.listen();"
        "const {address,port}=runtime.httpServer.address();"
        "assert.equal(address,'0.0.0.0','listener address');"
        "await new Promise((resolve,reject)=>{"
        "const socket=createConnection({host:peer,port});"
        "socket.setTimeout(3000,()=>{socket.destroy();reject(new Error('timeout'));});"
        "socket.once('connect',()=>{socket.destroy();resolve();});"
        "socket.once('error',reject);});"
        "const base='http://127.0.0.1:'+port;"
        "assert.equal((await fetch(base+'/')).status,200);"
        # The owner learns the capability only from the server's own log line.
        "const link=lines.map(line=>/http:\\/\\/127\\.0\\.0\\.1:\\d+\\/#capability="
        "[\\w-]{43}/.exec(line)?.[0]).find(Boolean);"
        "assert.ok(link,'announced access link');"
        "assert.equal(new URL(link).port,String(port));"
        "const capability='Bearer '+new URL(link).hash.slice(12);"
        "const call=(path,host,headers)=>new Promise((resolve,reject)=>{"
        "const req=request('http://'+peer+':'+port+path,{localAddress:peer,"
        "headers:{host,origin:'http://'+host,'x-forwarded-for':'127.0.0.1',"
        "...headers}},response=>{response.resume();resolve(response.statusCode);});"
        "req.once('error',reject);req.end();});"
        "for(const host of ['127.0.0.1:'+port,'100.64.0.1:'+port,"
        "'machine.tailnet.ts.net:'+port]){"
        "assert.equal(await call('/',host,{}),200,'remote asset '+host);"
        "assert.equal(await call('/api/monitor/health',host,{}),401,"
        "'remote peer '+host);"
        "assert.equal(await call('/api/monitor/health',host,"
        "{authorization:capability}),503,'admitted peer '+host);"
        "assert.equal(await call('/api/monitor/health',host,"
        "{authorization:capability,origin:'http://foreign.example'}),403,"
        "'foreign origin '+host);}"
        "if(mode==='dev'){"
        "const upgrade=(host,protocol,headers)=>new Promise((resolve,reject)=>{"
        "const call=request('http://'+peer+':'+port+'/?token='"
        "+runtime.config.webSocketToken,"
        "{localAddress:peer,headers:{host,origin:'http://'+host,connection:'Upgrade',"
        "upgrade:'websocket','sec-websocket-version':'13',"
        "'sec-websocket-key':'dGhlIHNhbXBsZSBub25jZQ==',"
        "'sec-websocket-protocol':protocol,...headers}});"
        "call.once('upgrade',(response,socket)=>{socket.destroy();"
        "resolve(response.statusCode);});"
        "call.once('response',response=>{response.resume();"
        "resolve(response.statusCode);});"
        "call.once('error',error=>resolve(error.code));"
        "call.setTimeout(3000,()=>{call.destroy();"
        "reject(new Error('upgrade timeout'));});"
        "call.end();});"
        "for(const protocol of ['vite-hmr','vite-ping']){"
        "for(const host of ['127.0.0.1:'+port,'100.64.0.1:'+port]){"
        "assert.equal(await upgrade(host,protocol,{}),"
        "'ECONNRESET','WebSocket without capability '+protocol+' '+host);"
        "assert.equal(await upgrade(host,protocol,"
        "{authorization:capability,origin:'http://foreign.example'}),"
        "'ECONNRESET','foreign WebSocket '+protocol+' '+host);"
        "assert.equal(await upgrade(host,protocol,{authorization:capability}),"
        "101,'admitted WebSocket '+protocol+' '+host);}}}"
        "} finally {if(mode==='dev')await runtime.close();"
        "else {runtime.httpServer.closeAllConnections();"
        "await new Promise(resolve=>runtime.httpServer.close(resolve));}}"
    )
    _run_node(
        script,
        mode,
        second_loopback_address,
        cwd=root,
        VAULTSPEC_RAG_STATUS_DIR=str(tmp_path),
    )
