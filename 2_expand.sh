#!/bin/sh
set -eu

# -----------------------------------------------------------------------------
# Script: 2_expand.sh
# Description: Configures Extroot (overlay) and SWAP on an external storage device.
#              Expanded to support QEMU/Virtual environments with raw disks.
# Usage: ./2_expand.sh [swap_size_mb] [device]
# -----------------------------------------------------------------------------

SWAP_SIZE_MB=1024
DEVICE=""

# --- Helper Functions ---

log_info() {
    echo "[INFO] $1"
}

log_warn() {
    echo "[WARN] $1"
}

log_err() {
    echo "[ERROR] $1"
}

# [SIL-2] Robust UUID extraction with multiple fallbacks
get_device_uuid() {
    local dev="$1"
    local uuid=""

    # Method 1: OpenWrt 'block info'
    if command -v block >/dev/null 2>&1; then
        uuid=$(block info "$dev" 2>/dev/null | grep -o 'UUID="[^"]*"' | sed 's/UUID="//;s/"//' || true)
    fi

    # Method 2: Standard 'blkid'
    if [ -z "$uuid" ] && command -v blkid >/dev/null 2>&1; then
        uuid=$(blkid -s UUID -o value "$dev" 2>/dev/null || true)
    fi

    # Method 3: tune2fs (often available with e2fsprogs)
    if [ -z "$uuid" ] && command -v tune2fs >/dev/null 2>&1; then
        uuid=$(tune2fs -l "$dev" 2>/dev/null | awk '/Filesystem UUID/ {print $3}' || true)
    fi

    # Method 4: /dev/disk/by-uuid (if procd/udev populated it)
    if [ -z "$uuid" ] && [ -d /dev/disk/by-uuid ]; then
        uuid=$(ls -l /dev/disk/by-uuid 2>/dev/null | awk -v b="$(basename "$dev")" '$NF ~ ("/" b "$") {print $9; exit}' || true)
    fi

    # Method 5: Direct ext4 superblock read fallback using dd + od/hexdump
    if [ -z "$uuid" ]; then
        local hex_val=""
        if command -v od >/dev/null 2>&1; then
            hex_val=$(dd if="$dev" bs=1 skip=1128 count=16 2>/dev/null | od -An -tx1 | tr -d ' \n' || true)
        elif command -v hexdump >/dev/null 2>&1; then
            hex_val=$(dd if="$dev" bs=1 skip=1128 count=16 2>/dev/null | hexdump -e '16/1 "%02x"' || true)
        fi
        if [ -n "$hex_val" ] && [ "${#hex_val}" -eq 32 ]; then
            uuid=$(echo "$hex_val" | sed -E 's/(.{8})(.{4})(.{4})(.{4})(.{12})/\1-\2-\3-\4-\5/')
        fi
    fi

    echo "$uuid"
}

# [SIL-2] Robust package installation with local cache support
APK_UPDATED=0

install_pkg() {
    local pkg="$1"
    
    if apk info -e "$pkg" >/dev/null 2>&1; then
        return 0
    fi

    # Check for local bundled APK in common mount points/dirs
    # 1. /mnt/sys-bin (isolated system APKs in Smoke Test)
    # 2. /mnt/bin (where Smoke Test mounts APK disk)
    # 3. ./bin (relative to script)
    # 4. /root/deploy/bin (where 3_install.sh works)
    for dir in "/mnt/sys-bin" "/mnt/bin" "./bin" "/root/deploy/bin" "/tmp/bin"; do
        for candidate in "${dir}/${pkg}"[_-]*.apk; do
            if [ -f "$candidate" ]; then
                log_info "Installing $pkg from local bundle: $candidate"
                local sys_companions=""
                for sys_pat in fdisk libfdisk libsmartcols libblkid libuuid libncurses e2fsprogs libext2fs libcomerr libss block-mount blockd; do
                    for comp in "${dir}/${sys_pat}"[_-]*.apk; do
                        [ -f "$comp" ] && sys_companions="$sys_companions $comp"
                    done
                done
                if apk add --no-network --allow-untrusted --force-overwrite "$candidate" $sys_companions; then
                    return 0
                fi
            fi
        done
    done

    # Fallback to online feeds (ensure package index is updated at least once)
    if [ "$APK_UPDATED" -eq 0 ]; then
        apk update || log_warn "Failed to update package database before installing $pkg."
        APK_UPDATED=1
    fi
    log_info "Attempting to install $pkg from feeds..."
    if apk add "$pkg"; then
        return 0
    fi

    log_warn "Failed to install $pkg. System might be unstable or missing features."
    return 1
}

# --- Argument Parsing ---

if [ -n "${1:-}" ]; then
    SWAP_SIZE_MB="$1"
fi

if [ -n "${2:-}" ]; then
    DEVICE="$2"
fi

echo ""
echo "--- Starting Extroot and SWAP Script (Robust Mode) ---"

# --- 0. Device Identification & Auto-Partitioning ---

if [ -z "$DEVICE" ]; then
    echo "Attempting to find SD card device..."
    # Try to find a suitable candidate (sda1, sdb1, mmcblk0p1)
    CANDIDATE=$(grep -E 'sd[a-z]1|mmcblk[0-9]p1' /proc/partitions | sort -k 3 -n -r | head -n 1 | awk '{print $4}' || true)
    
    if [ -n "$CANDIDATE" ]; then
        DEVICE="/dev/$CANDIDATE"
    else
        # Try finding raw devices (sdb) common in VMs
        RAW_CANDIDATE=$(grep -E 'sd[a-z]$' /proc/partitions | grep -v 'sda' | head -n 1 | awk '{print $4}' || true)
        if [ -n "$RAW_CANDIDATE" ]; then
             DEVICE="/dev/$RAW_CANDIDATE"
             log_info "Identified raw device in VM: $DEVICE"
        fi
    fi
fi

if [ -z "$DEVICE" ]; then
    log_err "No suitable storage device found. Please specify manually."
    echo "Usage: $0 <swap_mb> <device>"
    exit 1
fi

log_info "Target device: $DEVICE"

# Check if device is a raw disk (no number at the end) and partition it if necessary
case "$DEVICE" in
    *[!0-9])
        log_warn "Device $DEVICE appears to be a raw disk (no partition detected)."
        echo "QEMU/VM Environment detected. Attempting to partition $DEVICE..."
        
        # Check if fdisk is available
        if ! command -v fdisk >/dev/null; then
            echo "Installing partitioning tools..."
            install_pkg fdisk || true
        fi
        
        if command -v fdisk >/dev/null; then
            echo "Creating partition table on $DEVICE..."
            # Create new DOS label, Primary partition 1, Use all space
            printf "o\nn\np\n1\n\n\nw\n" | fdisk "$DEVICE" || true
            
            # Refresh device list
            sync
            sleep 2
            
            # Update DEVICE target to the new partition
            if [ -e "${DEVICE}1" ]; then
                DEVICE="${DEVICE}1"
                log_info "Successfully partitioned. New target: $DEVICE"
            else
                log_warn "Partitioning failed or ${DEVICE}1 not found. Falling back to raw device."
            fi
        else
            log_warn "fdisk not available. Falling back to raw device."
        fi
        ;;
esac

# --- 1. Dependencies ---

echo "1. Checking and installing required packages..."
# [SIL-2] Skip online package feed update if local packages are present to avoid network timeouts
HAS_LOCAL_APKS=0
for dir in "/mnt/bin" "./bin" "/root/deploy/bin" "/tmp/bin"; do
    for f in "${dir}"/*.apk; do
        if [ -f "$f" ]; then
            HAS_LOCAL_APKS=1
            break 2
        fi
    done
done

if [ "$HAS_LOCAL_APKS" -eq 1 ]; then
    log_info "Local candidate packages detected. Skipping online repository update."
else
    # [FIX] Update package feeds before attempting to install packages
    apk update || log_warn "Failed to update package database. Trying installation anyway..."
fi
install_pkg e2fsprogs || true
install_pkg block-mount || true
install_pkg fdisk || true

# --- 2. Extroot Configuration ---

echo "2. Verifying Extroot configuration..."

# Check if extroot is already active on this device
TARGET_UUID=$(get_device_uuid "$DEVICE")

if [ -n "$TARGET_UUID" ] && command -v block >/dev/null && block info 2>/dev/null | grep "/overlay" | grep -q "$TARGET_UUID"; then
    echo "   [OK] Extroot is already active on $DEVICE."
    SKIP_EXTROOT=1
else
    echo "   [FAIL] Extroot is not active on $DEVICE."
    SKIP_EXTROOT=0
fi

if [ "$SKIP_EXTROOT" -eq 0 ]; then
    echo "2.1 Extroot requires configuration. Proceeding to format and configure..."
    
    # Confirmation skip check via UCI or Environment Variable
    UCI_FORCE=$(uci -q get mcubridge.general.extroot_force 2>/dev/null || true)
    if [ "${UCI_FORCE:-0}" != "1" ] && [ "${FORCE:-0}" != "1" ]; then
        echo -n "CONFIRM: $DEVICE will be formatted and configured as overlay. Continue? [y/N]: "
        read -r CONFIRM || CONFIRM=""
        if [ "$CONFIRM" != "y" ] && [ "$CONFIRM" != "Y" ]; then
            echo "   Aborted by user."
            exit 0
        fi
    fi
    echo "   >> Proceeding with formatting."

    echo "   2.2 Unmounting and formatting $DEVICE to ext4..."
    # Exact device match before unmounting (avoids matching /dev/sdc10 when targeting /dev/sdc1)
    mount | awk -v dev="$DEVICE" '$1 == dev {print $3}' | xargs -r umount -f >/dev/null 2>&1 || true
    
    # Format
    mkfs.ext4 -F -L extroot "$DEVICE" >/dev/null
    
    echo "   2.3 Configuring /etc/config/fstab for the new overlay..."
    UUID=$(get_device_uuid "$DEVICE")
    echo "   Extracted UUID: '$UUID'"
    
    if [ -z "$UUID" ]; then
        log_err "Failed to get UUID for $DEVICE"
        exit 1
    fi

    # Ensure /overlay mount point exists on direct ext4 rootfs images
    mkdir -p /overlay

    # Configure fstab via UCI
    uci -q delete fstab.overlay || true
    uci set fstab.overlay="mount"
    uci set fstab.overlay.uuid="$UUID"
    uci set fstab.overlay.target="/overlay"
    uci set fstab.overlay.enabled='1'
    uci commit fstab
    
    echo "   fstab update with uci finished."

    echo "   2.4 Handling overlay fallback..."
    # In QEMU/VM with direct rootfs mount, /overlay might not exist or be a tmpfs.
    # We skip copying data if we are already on a writable rootfs to avoid circular copies.
    
    ROOT_DEV=$(mount | awk '$3 == "/" {print $1; exit}' || true)
    if [ "$ROOT_DEV" = "/dev/root" ] || [ "$ROOT_DEV" = "/dev/sda" ]; then
        echo "   [INFO] Detected direct rootfs mount ($ROOT_DEV). Skipping data copy to avoid duplication."
    else
        echo "   2.5 Creating temporary mount point and copying data..."
        mkdir -p /mnt/new_overlay
        mount "$DEVICE" /mnt/new_overlay
        # Copy current overlay data to new device
        if [ -d /overlay ]; then
            cp -a -f /overlay/. /mnt/new_overlay
        fi
        umount /mnt/new_overlay
        rmdir /mnt/new_overlay
    fi
fi

# --- 3. SWAP Configuration ---

echo "3. Verifying SWAP configuration..."
# Check if swap is active
if free | grep -q "Swap:.*[1-9]"; then
    echo "   [OK] SWAP is already active."
else
    echo "   [FAIL] SWAP is not active."
    echo "3.1 SWAP requires configuration. Proceeding to create the ${SWAP_SIZE_MB}MB file..."
    
    # Mount temporarily to create swap file
    mkdir -p /mnt/swap_temp
    mount "$DEVICE" /mnt/swap_temp
    
    # --- Space Check (Added) ---
    DF_OUT=$(df -k /mnt/swap_temp | tail -n 1)
    AVAIL_KB=$(echo "$DF_OUT" | awk '{print $4}')
    REQ_KB=$(($SWAP_SIZE_MB * 1024))
    
    echo "   Available space: $((AVAIL_KB/1024))MB. Required: ${SWAP_SIZE_MB}MB."
    
    if [ "$AVAIL_KB" -lt "$REQ_KB" ]; then
        log_err "Insufficient space on device for swap file."
        log_warn "Please use a larger disk (e.g. 2GB) or reduce swap size."
        umount /mnt/swap_temp
        rmdir /mnt/swap_temp
        exit 1
    fi
    # ---------------------------
    
    if [ -f /mnt/swap_temp/swapfile ]; then
        echo "   Swapfile already exists, re-using."
        chmod 600 /mnt/swap_temp/swapfile
    else
        echo "   Creating and configuring the SWAP file (this may take a moment)..."
        dd if=/dev/zero of=/mnt/swap_temp/swapfile bs=1M count="$SWAP_SIZE_MB"
        chmod 600 /mnt/swap_temp/swapfile
        mkswap /mnt/swap_temp/swapfile
    fi
    
    # Configure fstab for swap
    uci -q delete fstab.swap || true
    uci set fstab.swap="swap"
    uci set fstab.swap.device="/overlay/swapfile"
    uci set fstab.swap.enabled='1'
    uci commit fstab
    
    umount /mnt/swap_temp
    rmdir /mnt/swap_temp
    
    echo "   SWAP configured. It will be enabled on next boot."
fi

# --- 4. Service Enablement ---

echo "4. Ensuring fstab init script is enabled for future boots..."
/etc/init.d/fstab enable
/etc/init.d/fstab start

echo "5. Configuration saved. System will reboot in 5 seconds."
echo "   After reboot, run 'df -h' and 'free' to verify."
sleep 5
reboot
