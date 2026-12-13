"""Install the bundled DSH dispatch code into an already registered local installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import tomllib
from datetime import datetime
from dispatch_setup import plan_dispatch, VERSION


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def read(path):
    return path.read_bytes() if path.exists() else None


def replace(path, before, after):
    if path.resolve()!=path or read(path)!=before:
        raise ValueError("File changed or redirected while updating: "+str(path))
    if after is None:
        path.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(after)
        tmp=Path(f.name)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def commit(files):
    changed=[]
    try:
        for p,old,new in files:
            if old!=new:
                replace(p,old,new)
                changed.append((p,new,old))
        if any(read(p)!=data for p,_,data in files):
            raise ValueError("Dispatch verification failed after write")
    except BaseException:
        for rollback in reversed(changed):
            replace(*rollback)
        raise


def backup(files, root):
    base=root/".local/backups"
    if base.resolve()!=base:
        raise ValueError("Expected a local DSH backup directory")
    directory=base/("dispatch-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    directory.mkdir(parents=True,exist_ok=False)
    entries=[]
    for p,old,new in files:
        if old==new:continue
        if old is not None:
            copy=directory/str(len(entries))
            copy.write_bytes(old)
            if digest(copy.read_bytes())!=digest(old):
                raise ValueError("Backup verification failed")
        entries.append(dict(path=str(p),old=digest(old),new=digest(new)))
    (directory/"dispatch.json").write_text(json.dumps(entries,indent=2),encoding="utf-8")
    return directory


def restore(directory, root, allowed):
    folder=directory.resolve(strict=True)
    if folder.parent!=root/".local/backups" or not folder.name.startswith("dispatch-"):
        raise ValueError("Expected an original dispatch backup on this machine")
    files=[]
    for i,e in enumerate(json.loads((folder/"dispatch.json").read_text(encoding="utf-8"))):
        p=Path(e["path"])
        if p not in allowed or p.resolve()!=p or p in {f[0] for f in files}:
            raise ValueError("Unexpected restore target")
        old=(folder/str(i)).read_bytes() if e["old"] else None
        current=read(p)
        if digest(current)!=e["new"] or digest(old)!=e["old"]:
            raise ValueError("File or backup changed. Nothing restored.")
        files.append((p,current,old))
    commit(files)


def resolve_installation(home,requested=None):
    cfg=tomllib.loads((home/"config.toml").read_text(encoding="utf-8-sig"))
    if cfg.get("plugins",{}).get("dsh-collaborator@personal",{}).get("enabled") is not True:
        raise ValueError("Enable the DSH collaborator plugin in the selected profile first.")
    entry=cfg.get("mcp_servers",{}).get("agent-bridge",{})
    cached=entry.get("env",{}).get("BRIDGE_DSH_MCP")
    parent=home/"plugins/cache/personal/dsh-collaborator"
    files=sorted(parent.glob("*/.mcp.json"),key=lambda p:p.stat().st_mtime,reverse=True)
    if cached and Path(cached).is_file():
        files=[Path(cached)]
    for manifest in files:
        if not manifest.resolve().is_relative_to(parent):
            raise ValueError("Unexpected DSH plugin location")
        entry=json.loads(manifest.read_text(encoding="utf-8-sig"))["mcpServers"]["deepseek-harness"]
        for arg in entry.get("args",[]):
            script=Path(arg)
            if script.name!="codex-bridge-launch.py" or not script.is_absolute() or not script.exists():
                continue
            root=script.resolve().parents[1]
            if requested and requested.resolve()!=root:continue
            if (root/"scripts/codex-bridge-core.mjs").is_file():
                return root,manifest
    raise ValueError("No matching registered DSH deployment. Check the active plugin path.")


def targets(root,manifest,home):
    paths={root/item for item in ("scripts/codex-bridge-core.mjs","scripts/codex-bridge-plugin.mjs",
           "scripts/dispatch-v2.mjs","scripts/codex-plugin-probe.mjs","tests/codex-bridge-live.mjs",
           "config/codex-plugin/skill.md","config/codex-plugin/global-rule.md","config/capabilities.json",
           "scripts/runtime.mjs","scripts/validate-portable.mjs")}
    paths.update({home/"AGENTS.md",home/"AGENTS.override.md"})
    skill=Path("skills/dsh-collaborator/SKILL.md")
    paths.add(manifest.parent/skill)
    if home==Path.home().resolve()/".codex":
        paths.add(home.parent/"plugins/dsh-collaborator"/skill)
    return paths


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home",type=Path,default=Path(os.environ.get("CODEX_HOME") or Path.home()/".codex"))
    parser.add_argument("--dsh-root",type=Path)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--check",action="store_true")
    mode.add_argument("--rollback",type=Path)
    opts=parser.parse_args()
    home=opts.codex_home.resolve()
    root,manifest=resolve_installation(home,opts.dsh_root)
    paths=targets(root,manifest,home)
    if opts.rollback:
        restore(opts.rollback,root,paths)
        print("Restored. Reload the desktop and plugin connections when idle.")
        return
    changes=plan_dispatch(root,manifest=manifest,codex_home=home)
    if any(p not in paths for p,_,_ in changes):
        raise ValueError("Unexpected dispatch target")
    count=sum(old!=new for _,old,new in changes)
    print(f"Task Monitor dispatch {VERSION}: {count} changes. DSH: {root}")
    if count and not opts.check:
        saved=backup(changes,root)
        print("Verified backup:",saved)
        commit(changes)
        print("Installed and checked. Restart DSH and refresh MCP connections when idle.")
    elif not count:
        print("Already up to date.")


if __name__=="__main__":
    main()
