#!/usr/bin/env python3
"""
OpenWrt Smoke Test using QEMU (MIPS Malta).

Runs the full deployment pipeline inside a QEMU VM:
  1. Boot OpenWrt
  2. Run 2_expand.sh (extroot + swap on /dev/sdc) → reboot
  3. Run 3_install.sh (system deps, project APKs, secrets, daemon start)
  4. Verify mcubridge is running

Requires: qemu-system-mips, python3-pexpect, e2fsprogs
"""

from __future__ import annotations

import gzip
import os
import shutil
import subprocess
import sys
import tempfile
from enum import StrEnum
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import tenacity
import typer


def log_info(msg: str) -> None:
    sys.stdout.write(f"{msg}\n")
    sys.stdout.flush()


def log_error(msg: str) -> None:
    sys.stderr.write(f"{msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
OPENWRT_VERSION = "25.12.6"
TARGET = "malta/be"
BASE_URL = f"https://downloads.openwrt.org/releases/{OPENWRT_VERSION}/targets/{TARGET}"
KERNEL_FILE = f"openwrt-{OPENWRT_VERSION}-malta-be-vmlinux.elf"
ROOTFS_GZ = f"openwrt-{OPENWRT_VERSION}-malta-be-rootfs-ext4.img.gz"
ROOTFS_IMG = "openwrt-rootfs.img"

APK_DISK_MB = 128  # APKs + deploy scripts
EXTROOT_DISK_MB = 2048  # extroot overlay + swap

PROMPT = r"root@.*:.*#"
DEPLOY_SCRIPTS = ["2_expand.sh", "3_install.sh"]
DEFAULT_STANDALONE_SSH_PORT = 2222
DEFAULT_STANDALONE_LUCI_PORT = 8080


class SmokeMode(StrEnum):
    CI = "ci"
    STANDALONE = "standalone"


SYS_APKS_BASE_URL = f"https://downloads.openwrt.org/releases/{OPENWRT_VERSION}/packages/mips_24kc/base"
SYS_APKS_TARGET_URL = f"https://downloads.openwrt.org/releases/{OPENWRT_VERSION}/targets/{TARGET}/packages"

SYS_APKS = [
    ("fdisk-2.41.5-r1.apk", SYS_APKS_BASE_URL),
    ("libfdisk1-2.41.5-r1.apk", SYS_APKS_BASE_URL),
    ("libsmartcols1-2.41.5-r1.apk", SYS_APKS_BASE_URL),
    ("libblkid1-2.41.5-r1.apk", SYS_APKS_BASE_URL),
    ("libuuid1-2.41.5-r1.apk", SYS_APKS_BASE_URL),
    ("libncurses6-6.4-r3.apk", SYS_APKS_BASE_URL),
    ("e2fsprogs-1.47.3-r1.apk", SYS_APKS_BASE_URL),
    ("libext2fs2-1.47.3-r1.apk", SYS_APKS_BASE_URL),
    ("libcomerr0-1.47.3-r1.apk", SYS_APKS_BASE_URL),
    ("libss2-1.47.3-r1.apk", SYS_APKS_BASE_URL),
    ("block-mount-2026.05.23~16718b6e-r1.apk", SYS_APKS_TARGET_URL),
    ("blockd-2026.05.23~16718b6e-r1.apk", SYS_APKS_TARGET_URL),
]


class _ApkLinkParser(HTMLParser):
    def __init__(self, prefix: str) -> None:
        super().__init__()
        self.prefix = prefix
        self.matches: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            for name, val in attrs:
                if name.lower() == "href" and val and val.endswith(".apk"):
                    fname = val.rsplit("/", 1)[-1]
                    if (
                        fname.startswith(f"{self.prefix}-")
                        and len(fname) > len(self.prefix) + 1
                        and fname[len(self.prefix) + 1].isdigit()
                    ):
                        self.matches.append(fname)


def _resolve_package_name(base_url: str, pkg_prefix: str) -> str | None:
    try:
        with urlopen(base_url, timeout=15.0) as resp:
            raw_bytes: bytes = resp.read()
        text = raw_bytes.decode("utf-8")
        parser = _ApkLinkParser(pkg_prefix)
        parser.feed(text)
        if parser.matches:
            return max(parser.matches)
    except (URLError, TimeoutError, OSError, UnicodeDecodeError) as e:
        log_error(f"[WARN] Could not list directory {base_url}: {e}")
    return None


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[bytes]:
    log_info(f"[EXEC] {' '.join(cmd)}")
    return subprocess.run(cmd, check=check)


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------
def _is_retryable_download_error(exc: BaseException) -> bool:
    if isinstance(exc, HTTPError) and exc.code == 404:
        return False
    return isinstance(exc, (URLError, TimeoutError, OSError))


def _download_file_with_retry(url: str, filename: Path | str, attempts: int = 3) -> None:
    """Download a file via urllib.request with bounded exponential backoff using tenacity."""
    target_path = Path(filename)
    retryer = tenacity.Retrying(
        stop=tenacity.stop_after_attempt(attempts),
        wait=tenacity.wait_exponential(multiplier=1.0, min=1.0, max=10.0),
        retry=tenacity.retry_if_exception(_is_retryable_download_error),
        reraise=True,
    )

    def _download() -> None:
        with urlopen(url, timeout=30.0) as resp, target_path.open("wb") as f_out:
            shutil.copyfileobj(resp, f_out)

    retryer(_download)


# ---------------------------------------------------------------------------
# Image download
# ---------------------------------------------------------------------------
def download_images(*, reuse_rootfs: bool = False) -> None:
    log_info("[INFO] Downloading OpenWrt images...")
    kernel_path = Path(KERNEL_FILE)
    if not kernel_path.exists():
        log_info(f"[INFO] Downloading kernel {KERNEL_FILE}...")
        _download_file_with_retry(f"{BASE_URL}/{KERNEL_FILE}", kernel_path)

    rootfs_img = Path(ROOTFS_IMG)
    if reuse_rootfs and rootfs_img.exists():
        log_info(f"[INFO] Reusing existing {ROOTFS_IMG} (standalone persistence).")
        return

    rootfs_gz = Path(ROOTFS_GZ)
    if not rootfs_gz.exists():
        log_info(f"[INFO] Downloading rootfs {ROOTFS_GZ}...")
        _download_file_with_retry(f"{BASE_URL}/{ROOTFS_GZ}", rootfs_gz)

    log_info(f"[INFO] Decompressing pristine {ROOTFS_GZ} -> {ROOTFS_IMG}...")
    with gzip.open(rootfs_gz, "rb") as f_in, rootfs_img.open("wb") as f_out:
        shutil.copyfileobj(f_in, f_out)

    # Expand rootfs image to 512MB so / has ample space for Python 3 + project APKs
    with rootfs_img.open("r+b") as f_rw:
        f_rw.truncate(512 * 1024 * 1024)
    if shutil.which("e2fsck") and shutil.which("resize2fs"):
        run(["e2fsck", "-fy", str(rootfs_img)], check=False)
        run(["resize2fs", str(rootfs_img)], check=False)


# ---------------------------------------------------------------------------
# System APK download
# ---------------------------------------------------------------------------
def download_system_apks(dest_dir: Path) -> None:
    """Download the required OpenWrt system APKs to a host folder."""
    log_info(f"[INFO] Downloading system APKs to {dest_dir}...")
    dest_dir.mkdir(exist_ok=True, parents=True)

    for filename, base_url in SYS_APKS:
        pkg_prefix = filename.split("-202")[0] if "-202" in filename else filename.split("-")[0]
        existing = list(dest_dir.glob(f"{pkg_prefix}-[0-9]*.apk"))
        if existing:
            log_info(f"[INFO] {existing[0].name} already exists, skipping download.")
            continue

        file_path = dest_dir / filename
        url = f"{base_url}/{filename}"
        log_info(f"[INFO] Downloading {url} -> {file_path}")
        try:
            _download_file_with_retry(url, file_path)
        except HTTPError as e:
            if e.code == 404:
                log_info(f"[WARN] {filename} returned 404, attempting dynamic resolution...")
                alt_url = SYS_APKS_TARGET_URL if base_url == SYS_APKS_BASE_URL else SYS_APKS_BASE_URL
                resolved_ok = False
                for candidate_base in (base_url, alt_url):
                    resolved_name = _resolve_package_name(candidate_base, pkg_prefix)
                    if resolved_name:
                        resolved_url = f"{candidate_base}/{resolved_name}"
                        resolved_file_path = dest_dir / resolved_name
                        log_info(f"[INFO] Resolved to {resolved_url} -> {resolved_file_path}")
                        _download_file_with_retry(resolved_url, resolved_file_path)
                        resolved_ok = True
                        break
                if resolved_ok:
                    continue
            log_error(f"[ERROR] Failed to download {url}: {e}")
            raise
        except (URLError, OSError, tenacity.RetryError) as e:
            log_error(f"[ERROR] Failed to download {url} after retries: {e}")
            raise


# ---------------------------------------------------------------------------
# Disk creation
# ---------------------------------------------------------------------------
def create_apk_disk(apk_dir: Path, sys_apk_dir: Path, repo_root: Path) -> str:
    """Create an ext4 disk with APKs in bin/ and deploy scripts at root."""
    log_info("[INFO] Creating APK data disk...")
    apk_disk = "apks.img"
    apk_path = Path(apk_disk)
    with apk_path.open("wb") as f:
        f.truncate(APK_DISK_MB * 1024 * 1024)

    with tempfile.TemporaryDirectory(prefix="mcubridge_apks_") as temp_stage:
        stage_dir = Path(temp_stage)
        bin_dir = stage_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)

        apk_files = list(apk_dir.glob("*.apk"))
        for apk in apk_files:
            shutil.copy2(apk, bin_dir / apk.name)
        log_info(f"[INFO] Copied {len(apk_files)} project APKs to disk bin/.")

        sys_bin_dir = stage_dir / "sys-bin"
        sys_bin_dir.mkdir(parents=True, exist_ok=True)
        sys_apk_files = list(sys_apk_dir.glob("*.apk"))
        for apk in sys_apk_files:
            shutil.copy2(apk, bin_dir / apk.name)
            shutil.copy2(apk, sys_bin_dir / apk.name)
        log_info(f"[INFO] Copied {len(sys_apk_files)} system APKs to disk bin/ and sys-bin/.")

        # Copy deploy scripts
        for script in DEPLOY_SCRIPTS:
            src = repo_root / script
            if src.exists():
                dst = stage_dir / script
                shutil.copy2(src, dst)
                dst.chmod(0o755)
                log_info(f"[INFO] Copied {script} to disk.")
            else:
                log_error(f"[WARN] {script} not found at {src}")

        run(["mkfs.ext4", "-F", "-d", str(stage_dir), apk_disk])

    return apk_disk


def create_extroot_disk(*, reuse_existing: bool = False) -> str:
    """Create an empty raw disk for extroot + swap (or reuse an existing one)."""
    extroot_disk = "extroot.img"
    extroot_path = Path(extroot_disk)
    if reuse_existing and extroot_path.exists():
        log_info(f"[INFO] Reusing existing {extroot_disk}.")
        return extroot_disk
    log_info(f"[INFO] Creating {EXTROOT_DISK_MB}MB extroot disk...")
    with extroot_path.open("wb") as f:
        f.truncate(EXTROOT_DISK_MB * 1024 * 1024)
    return extroot_disk


# ---------------------------------------------------------------------------
# QEMU helpers
# ---------------------------------------------------------------------------
def build_qemu_cmd(
    apk_disk: str | None,
    extroot_disk: str,
    *,
    memory_mb: int = 256,
    ssh_port: int | None = None,
    luci_port: int | None = None,
    gateway_port: int | None = None,
) -> list[str]:
    netdev_opts = ["user", "id=net0", "ipv6=off"]
    for host_port, guest_port in ((ssh_port, 22), (luci_port, 80), (gateway_port, 5555)):
        if host_port is not None and host_port > 0:
            netdev_opts.append(f"hostfwd=tcp::{host_port}-:{guest_port}")

    cmd = [
        "qemu-system-mips",
        "-M",
        "malta",
        "-kernel",
        KERNEL_FILE,
        "-drive",
        f"file={ROOTFS_IMG},format=raw,if=ide",  # sda — rootfs
    ]
    if apk_disk is not None:
        cmd.extend(["-drive", f"file={apk_disk},format=raw,if=ide"])  # sdb — APKs + scripts
    cmd.extend(
        [
            "-drive",
            f"file={extroot_disk},format=raw,if=ide",  # sdc (or sdb) — extroot target
            "-append",
            "root=/dev/sda rw console=ttyS0",
            "-nographic",
            "-serial",
            "mon:stdio",
            "-m",
            str(memory_mb),
            # [SIL-2] Improved QEMU networking for Malta (pcnet is more native than virtio)
            "-netdev",
            ",".join(netdev_opts),
            "-device",
            "pcnet,netdev=net0",
        ]
    )
    return cmd


def wait_for_prompt(child: Any, timeout: int = 30) -> None:
    child.expect(PROMPT, timeout=timeout)


def send_and_wait(child: Any, cmd: str, timeout: int = 30) -> None:
    child.sendline(cmd)
    wait_for_prompt(child, timeout)


def wait_for_boot(child: Any, timeout: int = 180) -> None:
    """Wait for OpenWrt console prompt after boot."""
    child.expect("Please press Enter to activate this console", timeout=timeout)
    child.sendline("")
    wait_for_prompt(child, timeout=60)


def _configure_qemu_network(child: Any) -> None:
    """Bring up IPv4 DHCP networking and time/wget defaults inside QEMU OpenWrt."""
    send_and_wait(
        child,
        "sysctl -w net.ipv6.conf.all.disable_ipv6=1 || true; "
        "sysctl -w net.ipv6.conf.default.disable_ipv6=1 || true; "
        "uci set network.lan.proto='dhcp'; "
        "uci commit network; "
        "/etc/init.d/network restart",
        timeout=30,
    )
    # [SIL-2] Strong Network Fix: DNS + Time + Force IPv4 for wget
    # Avoid overwriting nameserver 8.8.8.8 in QEMU SLIRP as it breaks DNS forwarding via gateway (10.0.2.3)
    send_and_wait(child, "date -s '2026-01-01 12:00:00'", timeout=5)
    send_and_wait(child, "echo 'alias wget=\"wget -4\"' >> /etc/profile", timeout=5)
    send_and_wait(
        child,
        "sed -i 's/https:/http:/g' /etc/apk/repositories /etc/apk/repositories.d/*.list 2>/dev/null || true",
        timeout=5,
    )
    send_and_wait(child, "ping -c 2 8.8.8.8 || true", timeout=15)
    send_and_wait(child, "sleep 10", timeout=15)


def _assert_guest_check(child: Any, command: str, tag: str, error_message: str, timeout: int = 10) -> None:
    """Run a guest shell check and raise ValueError if it reports failure."""
    child.sendline(f"{command} && echo 'VERIFY_{tag}_OK' || echo 'VERIFY_{tag}_FAIL'")
    child.expect(rf"VERIFY_{tag}_(OK|FAIL)", timeout=timeout)
    if f"VERIFY_{tag}_FAIL" in child.after:
        raise ValueError(error_message)
    wait_for_prompt(child, timeout=timeout)


# ---------------------------------------------------------------------------
# Test phases
# ---------------------------------------------------------------------------
def phase_expand(child: Any) -> None:
    """Phase 1: Mount data disk, run 2_expand.sh, handle reboot."""
    log_info("[PHASE 1] Running 2_expand.sh (extroot + swap)...")

    send_and_wait(child, "mount /dev/sdb /mnt", timeout=10)

    # Copy script to writable location
    send_and_wait(child, "cp /mnt/2_expand.sh /root/2_expand.sh", timeout=5)
    send_and_wait(child, "chmod +x /root/2_expand.sh", timeout=5)
    # [SIL-2] Keep /mnt mounted during expansion so script can use local APKs

    # Pre-set UCI to skip interactive confirmation and enable internet
    send_and_wait(
        child,
        "touch /etc/config/mcubridge; "
        "uci set mcubridge.general=settings 2>/dev/null; "
        "uci set mcubridge.general.extroot_force=1 2>/dev/null; "
        "uci commit mcubridge 2>/dev/null || true",
        timeout=10,
    )

    _configure_qemu_network(child)

    # Run with 512MB swap and target /dev/sdc (script ends with sleep 5 + reboot)
    child.sendline("FORCE=1 /root/2_expand.sh 512 /dev/sdc")

    log_info("[WAIT] Waiting for reboot after 2_expand.sh...")
    wait_for_boot(child, timeout=180)
    log_info("[PHASE 1] Reboot complete. Extroot should be active.")

    # Verify
    send_and_wait(child, "mount | grep overlay || echo 'NO_OVERLAY'", timeout=10)
    send_and_wait(child, "free | head -3", timeout=10)


def phase_install(child: Any) -> None:
    """Phase 2: Mount data disk, run 3_install.sh."""
    log_info("[PHASE 2] Running 3_install.sh (full installation)...")

    # Mount APK disk again (post-reboot)
    send_and_wait(child, "mount /dev/sdb /mnt", timeout=10)

    # Set up workspace as 3_install.sh expects
    send_and_wait(child, "mkdir -p /root/deploy/bin", timeout=5)
    send_and_wait(child, "cp /mnt/3_install.sh /root/deploy/3_install.sh", timeout=5)
    send_and_wait(child, "chmod +x /root/deploy/3_install.sh", timeout=5)
    send_and_wait(child, "cp /mnt/bin/*.apk /root/deploy/bin/", timeout=10)
    send_and_wait(child, "umount /mnt", timeout=5)

    _configure_qemu_network(child)

    # Run non-interactively: pipe "n" for the PPP removal prompt
    child.sendline("cd /root/deploy && echo 'n' | FORCE=1 sh ./3_install.sh")

    # Wait for the final success message (long timeout for package installs)
    child.expect("Installation Complete", timeout=600)
    wait_for_prompt(child, timeout=30)
    log_info("[PHASE 2] 3_install.sh completed successfully.")


def phase_verify(child: Any) -> None:
    """Phase 3: Verify mcubridge installation and daemon."""
    log_info("[PHASE 3] Verifying installation...")

    _assert_guest_check(
        child,
        "test -x /etc/init.d/mcubridge",
        "INIT",
        "Verification failed: /etc/init.d/mcubridge not found or not executable.",
    )
    _assert_guest_check(
        child,
        "test -x /usr/bin/mcubridge-gateway",
        "GW",
        "Verification failed: /usr/bin/mcubridge-gateway not found or not executable.",
    )

    # 3. UCI configuration was created
    send_and_wait(child, "uci show mcubridge 2>/dev/null | head -10", timeout=10)

    # 4. Serial secret was generated (valid 64-character hex key)
    child.sendline("uci -q get mcubridge.general.serial_shared_secret")
    wait_for_prompt(child, timeout=10)
    output = getattr(child, "before", "")
    valid_secret = any(
        len(line.strip()) == 64 and all(c in "0123456789abcdefABCDEF" for c in line.strip())
        for line in output.splitlines()
    )
    if not valid_secret:
        raise ValueError(f"Verification failed: invalid serial_shared_secret in UCI. Output:\n{output}")

    _assert_guest_check(
        child,
        "ls -l /etc/rc.d/*mcubridge*",
        "RCD",
        "Verification failed: mcubridge service not enabled in /etc/rc.d/.",
    )

    version = (Path(__file__).resolve().parents[2] / "VERSION").read_text(encoding="utf-8").strip()
    _assert_guest_check(
        child,
        (
            "apk info -e mcubridge && "
            "apk info -e mcubridge-gateway && "
            "apk info -e luci-app-mcubridge && "
            f"apk info -v mcubridge | grep -q '{version}'"
        ),
        "APK",
        f"Verification failed: core mcubridge packages (v{version}) not properly installed in apk database.",
    )

    log_info("[SUCCESS] Full pipeline smoke test passed!")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def _resolve_optional_port(port: int | None, *, default_port: int | None) -> int | None:
    """Resolve an optional host-forwarded TCP port (0 disables forwarding)."""
    effective = default_port if port is None else port
    return effective if effective is not None and effective > 0 else None


def run_test(
    apk_disk: str | None,
    extroot_disk: str,
    *,
    mode: SmokeMode = SmokeMode.CI,
    skip_install: bool = False,
    memory_mb: int = 256,
    ssh_port: int | None = None,
    luci_port: int | None = None,
    gateway_port: int | None = None,
) -> None:
    log_info(f"[INFO] Starting QEMU Emulation (mode={mode.value})...")

    pexpect = __import__("pexpect")

    qemu_cmd = build_qemu_cmd(
        apk_disk,
        extroot_disk,
        memory_mb=memory_mb,
        ssh_port=ssh_port,
        luci_port=luci_port,
        gateway_port=gateway_port,
    )
    child: Any = pexpect.spawn(qemu_cmd[0], qemu_cmd[1:], encoding="utf-8", timeout=300)
    child.logfile = sys.stdout

    try:
        log_info("[WAIT] Waiting for OpenWrt to boot...")
        wait_for_boot(child, timeout=180)
        log_info("[INFO] Console active.")

        if not skip_install:
            phase_expand(child)
            phase_install(child)
            phase_verify(child)

        if mode is SmokeMode.STANDALONE:
            if ssh_port:
                log_info(f"[STANDALONE] SSH forwarded on localhost:{ssh_port} (ssh -p {ssh_port} root@127.0.0.1)")
            if luci_port:
                log_info(f"[STANDALONE] LuCI forwarded on http://127.0.0.1:{luci_port}")
            if gateway_port:
                log_info(f"[STANDALONE] Gateway forwarded on localhost:{gateway_port}")
            log_info("[STANDALONE] Attaching interactive OpenWrt console (Ctrl+A then X to exit QEMU)...")
            child.logfile = None
            child.interact()
            return

        child.sendline("poweroff")
        child.expect(pexpect.EOF, timeout=30)

    except (pexpect.ExceptionPexpect, OSError, ValueError) as e:
        log_error(f"\n[ERROR] Test failed: {e}")
        if hasattr(child, "before") and child.before:
            log_error(f"[DEBUG] Last output:\n{child.before[-500:]}")
        child.terminate(force=True)
        sys.exit(1)


app = typer.Typer(help="OpenWrt Smoke Test & Standalone QEMU VM (MIPS Malta).", add_completion=False)


@app.command()
def main(
    apk_directory: Annotated[
        Path | None, typer.Argument(help="Path to directory containing APK packages (optional with --skip-install)")
    ] = None,
    mode: Annotated[SmokeMode, typer.Option("--mode", "-m", help="Execution mode: ci or standalone")] = SmokeMode.CI,
    workdir: Annotated[
        Path | None, typer.Option("--workdir", "-w", help="Working directory for OpenWrt images and disks")
    ] = None,
    keep_disks: Annotated[
        bool, typer.Option("--keep-disks", help="Reuse existing rootfs and extroot images instead of recreating them")
    ] = False,
    skip_install: Annotated[
        bool, typer.Option("--skip-install", help="Standalone mode: boot straight to console without installers")
    ] = False,
    memory_mb: Annotated[int, typer.Option("--memory-mb", help="QEMU VM RAM in MiB")] = 256,
    ssh_port: Annotated[
        int | None, typer.Option("--ssh-port", help="Host TCP port forwarded to guest SSH :22 (0 disables)")
    ] = None,
    luci_port: Annotated[
        int | None, typer.Option("--luci-port", help="Host TCP port forwarded to guest HTTP/LuCI :80 (0 disables)")
    ] = None,
    gateway_port: Annotated[
        int | None, typer.Option("--gateway-port", help="Host TCP port forwarded to guest gateway :5555 (0 disables)")
    ] = None,
) -> None:
    if skip_install and mode is not SmokeMode.STANDALONE:
        raise typer.BadParameter("--skip-install is only supported with --mode standalone")
    if not skip_install and apk_directory is None:
        raise typer.BadParameter("apk_directory is required unless --skip-install is set")
    if memory_mb <= 0:
        raise typer.BadParameter("--memory-mb must be greater than zero")

    repo_root = (
        Path(os.environ["BUILD_WORKSPACE_DIRECTORY"])
        if os.environ.get("BUILD_WORKSPACE_DIRECTORY")
        else Path(__file__).resolve().parents[2]
    )
    if os.environ.get("BUILD_WORKSPACE_DIRECTORY"):
        os.chdir(repo_root)
    resolved_apk_dir = apk_directory.resolve() if apk_directory is not None else None
    orig_cwd = Path.cwd()
    if workdir is not None:
        workdir.mkdir(parents=True, exist_ok=True)
        os.chdir(workdir)

    try:
        reuse = keep_disks or skip_install
        download_images(reuse_rootfs=reuse)
        apk_disk: str | None = None
        if not skip_install and resolved_apk_dir is not None:
            sys_apk_dir = repo_root / "dl_sys_apks"
            download_system_apks(sys_apk_dir)
            apk_disk = create_apk_disk(resolved_apk_dir, sys_apk_dir, repo_root)
        extroot_disk = create_extroot_disk(reuse_existing=reuse)

        eff_ssh = _resolve_optional_port(
            ssh_port, default_port=DEFAULT_STANDALONE_SSH_PORT if mode is SmokeMode.STANDALONE else None
        )
        eff_luci = _resolve_optional_port(
            luci_port, default_port=DEFAULT_STANDALONE_LUCI_PORT if mode is SmokeMode.STANDALONE else None
        )
        eff_gateway = _resolve_optional_port(gateway_port, default_port=None)

        run_test(
            apk_disk,
            extroot_disk,
            mode=mode,
            skip_install=skip_install,
            memory_mb=memory_mb,
            ssh_port=eff_ssh,
            luci_port=eff_luci,
            gateway_port=eff_gateway,
        )
    finally:
        if workdir is not None:
            os.chdir(orig_cwd)


if __name__ == "__main__":
    app()
