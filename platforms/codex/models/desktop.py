#!/usr/bin/env python3
"""User-scoped macOS gateway. The listener stays owned by launchd across restarts."""
import argparse
import ctypes
import fcntl
import json
import os
import plistlib
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

sys.dont_write_bytecode = True
import mixed

HOME = Path.home()
CODEX = HOME/".codex"
ROOT = CODEX/"providers"/"swarm-mix"
CONFIG = CODEX/"config.toml"
BASE = CODEX/"native-router-models.json"
CATALOG = ROOT/"catalog.json"
META = ROOT/"local.json"
LABEL = "com.local.swarm-mix.codex"
AGENT = HOME/"Library"/"LaunchAgents"/(LABEL+".plist")
DOMAIN = "gui/"+str(os.getuid())
START = "# >>> swarm-mix desktop (managed)\n"
END = "# <<< swarm-mix desktop (managed)\n"


def atomic_write(path, content):
    raw = content if isinstance(content,bytes) else content.encode()
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name,path)


def config_text(original, url, enabled):
    settings = tomllib.loads(original)
    provider = 'model_provider = "openai"\n'
    catalog = 'model_catalog_json = '+json.dumps(str(BASE))+'\n'
    target = 'model_provider = "swarm_mix"\n'
    merged = 'model_catalog_json = '+json.dumps(str(CATALOG))+'\n'
    block = (START+'[model_providers.swarm_mix]\nname = "Swarm Mix"\nbase_url = '+json.dumps(url)+
             '\nwire_api = "responses"\nrequires_openai_auth = true\nstream_idle_timeout_ms = 360000\n'
             'request_max_retries = 0\nstream_max_retries = 0\n'+END)
    if enabled:
        if ("swarm_mix" in settings.get("model_providers",{}) or START in original or
                settings.get("model_provider")!="openai" or settings.get("model_catalog_json")!=str(BASE)
                or original.count(provider)!=1 or original.count(catalog)!=1 or not original.endswith("\n")):
            raise ValueError("Original Codex provider or catalog changed; no edits made")
        changed = original.replace(provider,target,1).replace(catalog,merged,1)+block
    else:
        if block not in original or target not in original or merged not in original:
            raise ValueError("Managed block changed; refusing to overwrite unrelated settings")
        changed = original.replace(block,"",1).replace(target,provider,1).replace(merged,catalog,1)
    other = tomllib.loads(changed)
    for obj in (settings, other):
        obj.pop("model_provider")
        obj.pop("model_catalog_json")
        obj.get("model_providers",{}).pop("swarm_mix",None)
        if not obj.get("model_providers"):
            obj.pop("model_providers",None)
    if settings != other:
        raise ValueError("Unrelated configuration changes")
    return changed


def swap(enable):
    url=json.loads(META.read_text())["url"]
    with CONFIG.open("r") as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        before=stream.read()
        after=config_text(before,url,enable)
        backup=ROOT/("config-"+str(time.time_ns())+".backup")
        atomic_write(backup,before)
        if CONFIG.is_symlink() or CONFIG.read_text()!=before:
            raise RuntimeError("Configuration changed while preparing switch")
        atomic_write(CONFIG,after)
        print("Preserved configuration:",backup.name)


def activated_socket():
    lib=ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    fds=ctypes.POINTER(ctypes.c_int)()
    count=ctypes.c_size_t()
    err=lib.launch_activate_socket(b"Gateway",ctypes.byref(fds),ctypes.byref(count))
    if err or count.value!=1:
        raise OSError("Missing launchd gateway socket")
    listener=socket.socket(fileno=fds[0])
    lib.free(fds)
    return listener


def serve():
    config=json.loads(META.read_text())
    listener=activated_socket()
    if listener.getsockname()!=("127.0.0.1",config["port"]):
        raise RuntimeError("Unexpected bind address")
    with mixed.Gateway(listener.getsockname(),mixed.Handler,bind_and_activate=False) as server:
        server.socket.close()
        server.socket=listener
        server.server_port=config["port"]
        server.path="/"+config["path"]+"/v1/responses"
        server.binary=config["binary"]
        server.routes=config["routes"]
        server.upstream={r["slug"] for r in json.loads(BASE.read_text())["models"] if not r["slug"].startswith("swarm/")}
        def renew():
            while True:
                try:
                    binary,routes=mixed.discover()
                    base=json.loads(BASE.read_text())
                    data=mixed.build_catalog(base,routes)
                    server.upstream={r["slug"] for r in base["models"] if not r["slug"].startswith("swarm/")}
                    server.routes,server.binary=routes,binary
                    atomic_write(CATALOG,json.dumps(data))
                except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError):
                    pass  # GPT routing is independent of Antigravity availability.
                time.sleep(900)
        threading.Thread(target=renew,daemon=True).start()
        server.serve_forever()


def check():
    import http.client
    config=json.loads(META.read_text())
    conn=http.client.HTTPConnection("127.0.0.1",config["port"],timeout=12)
    try:
        conn.request("GET","/"+config["path"]+"/v1/health")
        response=conn.getresponse()
        if response.status!=200 or response.read()!=b"ready":
            raise RuntimeError("Gateway not ready")
    finally:
        conn.close()
    mixed.check_upstream()
    print("Gateway and upstream ready")


def stage():
    mixed.check_upstream()
    if AGENT.exists() or META.exists() or ROOT.is_symlink():
        raise RuntimeError("Already staged. Check status before changing installation")
    binary,routes=mixed.discover()
    base=json.loads(BASE.read_text())
    catalog=mixed.build_catalog(base,routes)
    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        port=s.getsockname()[1]
    path=secrets.token_urlsafe(32)
    url=f"http://127.0.0.1:{port}/{path}/v1"
    config_text(CONFIG.read_text(),url,True)
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    os.chmod(ROOT,0o700)
    atomic_write(META,json.dumps(dict(port=port,path=path,url=url,binary=binary,routes=routes)))
    atomic_write(CATALOG,json.dumps(catalog))
    profile=config_text(CONFIG.read_text(),url,True)
    atomic_write(ROOT/"preview.toml",profile[profile.index(START):])
    env={"PATH":":".join([str(Path(binary).parent),"/usr/local/bin","/opt/homebrew/bin","/usr/bin","/bin","/usr/sbin","/sbin"])}
    for key in ["HTTP_PROXY","HTTPS_PROXY","NO_PROXY","no_proxy"]:
        value=os.environ.get(key,"")
        if value.startswith(("http://127.0.0.1:","http://localhost:")) and "@" not in value:
            env[key]=value
    env.update(NO_PROXY="localhost,127.0.0.1,::1",no_proxy="localhost,127.0.0.1,::1")
    spec={"Label":LABEL,"ProgramArguments":[sys.executable,"-B",str(Path(__file__).resolve()),"serve"],
          "WorkingDirectory":str(ROOT),"EnvironmentVariables":env,"RunAtLoad":True,"KeepAlive":True,
          "ThrottleInterval":5,"Umask":0o077,"StandardOutPath":"/dev/null","StandardErrorPath":"/dev/null",
          "Sockets":{"Gateway":{"SockNodeName":"127.0.0.1","SockServiceName":str(port),"SockFamily":"IPv4","SockType":"stream"}}}
    atomic_write(AGENT,plistlib.dumps(spec))
    subprocess.run(["/bin/launchctl","bootstrap",DOMAIN,str(AGENT)],check=True)
    check()
    print("Staged user gateway, Codex configuration unchanged")


def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["stage","serve","check","activate","rollback","stop"])
    p.add_argument("--allow-global-switch", action="store_true",
                   help="Explicitly opt into the legacy desktop-wide provider switch")
    options=p.parse_args()
    action=options.action
    if action=="activate" and not options.allow_global_switch:
        p.error("Global provider changes require --allow-global-switch. Use swarm-codex --mixed for one session.")
    if action=="serve":
        serve()
    elif action=="stage":
        stage()
    elif action=="check":
        check()
    elif action=="activate":
        check()
        swap(True)
    elif action=="rollback":
        swap(False)
        print("Original provider restored. Gateway stays available to existing sessions.")
    elif action=="stop":
        if tomllib.loads(CONFIG.read_text()).get("model_provider")=="swarm_mix":
            raise RuntimeError("Rollback before stopping the gateway")
        subprocess.run(["/bin/launchctl","bootout",DOMAIN+"/"+LABEL],check=True)
        os.replace(AGENT,ROOT/"disabled.plist")


if __name__=="__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    main()
