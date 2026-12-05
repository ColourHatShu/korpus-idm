"""Installs and verifies Chromium (Chrome / Edge) Native Messaging host manifests and Registry keys."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sys
from typing import Iterable

from . import __native_host_name__
from .models import default_data_root

# Deterministic RSA SubjectPublicKeyInfo public key (embedded in extension/manifest.json "key")
# so Chromium always assigns the exact same Extension ID on every unpacked load.
DEFAULT_EXTENSION_PUBLIC_KEY_B64 = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAzwXrQ3PI3JnEEPFi1WPT"
    "XLnqPuf0gVWac9wgVsCEq0yNa0CcbZTWPKhhpl9GLiXs22kPdt0n7RUqj7YvLwYn"
    "7uQODysrF99HNBgwQT6EDnFgtfGE5TEiTBSJevhjwX1ILLhhkRovoIfBbgZMTB1r"
    "7M/URof8LpAFMzh7hrsMHTXF0yBSU3QNvMlxV5po748buxEiBr+/gDZwTKkdQqgK"
    "fJ2oDqt3DNHyFeEiZ4SACfIsXltliodRN05WnLvfZ82rRIF9KOqbpD/+dm08rZ8E"
    "u8HjkaDtaaaRdNYv2eCZHvlMqAp+4baz/wpLtLrjmt5kHmRJ3MU+swPgVTqbatWB"
    "swIDAQAB"
)


def find_extension_dir() -> Path | None:
    """Finds the unpacked extension directory whether running frozen or from source."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir / "extension", exe_dir / "_internal" / "extension"])
    candidates.append(Path(__file__).resolve().parent.parent / "extension")
    for c in candidates:
        if (c / "manifest.json").exists():
            return c
    return None


def extension_id_from_public_key_b64(key_b64: str) -> str:
    """Computes Chromium's 32-character a-p extension ID from a base64 DER public key."""
    der = base64.b64decode(key_b64)
    digest = hashlib.sha256(der).digest()[:16]
    chars: list[str] = []
    for b in digest:
        chars.append(chr(ord("a") + ((b >> 4) & 0xF)))
        chars.append(chr(ord("a") + (b & 0xF)))
    return "".join(chars)


def read_extension_key_from_manifest(extension_dir: Path | None = None) -> str | None:
    ext_dir = extension_dir or find_extension_dir()
    if ext_dir is None:
        return DEFAULT_EXTENSION_PUBLIC_KEY_B64
    mf = ext_dir / "manifest.json"
    if not mf.exists():
        return DEFAULT_EXTENSION_PUBLIC_KEY_B64
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        return data.get("key") or DEFAULT_EXTENSION_PUBLIC_KEY_B64
    except Exception:
        return DEFAULT_EXTENSION_PUBLIC_KEY_B64


def generate_extension_keypair_b64() -> str:
    """Generates a 2048-bit RSA public key in base64 DER SubjectPublicKeyInfo format."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(der).decode("ascii")


def install_native_messaging_host(
    extra_extension_ids: Iterable[str] = (),
    data_root: Path | None = None,
    register_windows_registry: bool = True,
) -> dict[str, str]:
    """
    Creates native_host.cmd + NativeMessagingHosts JSON manifests and registers
    them in HKCU for Google Chrome and Microsoft Edge.
    """
    root = data_root or default_data_root()
    host_dir = root / "NativeHost"
    host_dir.mkdir(parents=True, exist_ok=True)

    project_root = Path(__file__).resolve().parent.parent
    py_exe = Path(sys.executable).resolve()

    if getattr(sys, "frozen", False):
        frozen_host = py_exe.parent / "NexusDMHost.exe"
        host_exec_path = str(frozen_host if frozen_host.exists() else py_exe)
        bat_path = host_dir / "native_host.cmd"
    else:
        bat_path = host_dir / "native_host.cmd"
        bat_content = (
            "@echo off\r\n"
            f'set PYTHONPATH={project_root}\r\n'
            f'"{py_exe}" -m idm_clone.native_host %*\r\n'
        )
        bat_path.write_text(bat_content, encoding="utf-8")
        host_exec_path = str(bat_path)

    origins: list[str] = []
    manifest_key = read_extension_key_from_manifest()
    if manifest_key:
        det_id = extension_id_from_public_key_b64(manifest_key)
        origins.append(f"chrome-extension://{det_id}/")

    for eid in extra_extension_ids:
        clean = eid.strip().lower()
        if len(clean) == 32 and all("a" <= c <= "p" for c in clean):
            origin = f"chrome-extension://{clean}/"
            if origin not in origins:
                origins.append(origin)

    manifest_data = {
        "name": __native_host_name__,
        "description": "NexusDM (IDM Clone) Native Messaging Host",
        "path": host_exec_path,
        "type": "stdio",
        "allowed_origins": origins,
    }

    chrome_manifest = host_dir / f"{__native_host_name__}.chrome.json"
    edge_manifest = host_dir / f"{__native_host_name__}.edge.json"
    chrome_manifest.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")
    edge_manifest.write_text(json.dumps(manifest_data, indent=2), encoding="utf-8")

    reg_results: dict[str, str] = {
        "host_cmd": str(bat_path),
        "chrome_manifest": str(chrome_manifest),
        "edge_manifest": str(edge_manifest),
        "allowed_origins": ", ".join(origins),
    }

    if register_windows_registry:
        import winreg

        targets = {
            "chrome_reg": (rf"Software\Google\Chrome\NativeMessagingHosts\{__native_host_name__}", str(chrome_manifest)),
            "edge_reg": (rf"Software\Microsoft\Edge\NativeMessagingHosts\{__native_host_name__}", str(edge_manifest)),
        }
        for label, (subkey, manifest_path) in targets.items():
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_WRITE) as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, manifest_path)
            reg_results[label] = f"HKCU\\{subkey}"

    return reg_results


def uninstall_native_messaging_host(
    data_root: Path | None = None,
    unregister_windows_registry: bool = True,
) -> None:
    """Removes Chrome/Edge Native Messaging registry keys and manifest files."""
    if unregister_windows_registry:
        try:
            import winreg

            for subkey in (
                rf"Software\Google\Chrome\NativeMessagingHosts\{__native_host_name__}",
                rf"Software\Microsoft\Edge\NativeMessagingHosts\{__native_host_name__}",
            ):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
                except FileNotFoundError:
                    pass
        except ImportError:
            pass

    root = data_root or default_data_root()
    host_dir = root / "NativeHost"
    if host_dir.exists():
        import shutil

        shutil.rmtree(host_dir, ignore_errors=True)


def check_native_messaging_installed() -> dict[str, bool]:
    status = {"chrome": False, "edge": False}
    try:
        import winreg

        for browser, subkey in (
            ("chrome", rf"Software\Google\Chrome\NativeMessagingHosts\{__native_host_name__}"),
            ("edge", rf"Software\Microsoft\Edge\NativeMessagingHosts\{__native_host_name__}"),
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val and Path(val).exists():
                        status[browser] = True
            except FileNotFoundError:
                pass
    except ImportError:
        pass
    return status


if __name__ == "__main__":
    result = install_native_messaging_host(sys.argv[1:])
    print(json.dumps(result, indent=2))
