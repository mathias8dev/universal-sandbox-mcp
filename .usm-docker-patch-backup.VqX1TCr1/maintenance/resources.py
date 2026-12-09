"""Opt-in migration of the exact old generated CPU profile; preserve custom policy."""
from __future__ import annotations

LEGACY={"FACTORY_MEMORY":"2g","FACTORY_CPUS":"2","FACTORY_PIDS":"512"}
UNLIMITED={key:"0" for key in LEGACY}


def resource_settings(text: str) -> dict[str,str]:
    found={}
    for line in text.splitlines():
        key,sep,value=line.partition("=")
        if sep and key in LEGACY:
            if key in found:
                raise ValueError("Duplicate resource setting: "+key)
            # A generated env file uses unquoted literal values. Do not silently
            # reinterpret a hand-edited setting or systemd syntax.
            found[key]=value
    return found


def migrate_legacy(maintenance: str, factory: str, *, enabled: bool):
    """Return candidate texts, effective CPU settings, and a non-secret note.

    Never remove a customized profile, even if one of its values equals an old
    default. Require both copies to contain the exact generated triple before
    the one-time explicitly requested migration. Missing keys already inherit
    the new zero defaults. Existing quotes/comments are not rewritten.
    """
    m=resource_settings(maintenance); f=resource_settings(factory)
    if not enabled:
        return maintenance,factory,f,"Existing resource configuration retained"
    if m!=LEGACY or f!=LEGACY:
        return maintenance,factory,f,"Custom, absent or differing resource configuration retained; missing keys default to unlimited"
    def replace(text):
        return "".join((line.partition("=")[0]+"=0"+("\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else "")) if line.partition("=")[0] in LEGACY else line for line in text.splitlines(keepends=True))
    return replace(maintenance),replace(factory),dict(UNLIMITED),"Exact legacy CPU profile migrated to unlimited (CPU/RAM/PID)"
