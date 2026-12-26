#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#
# Makes <name>.patched.img from stock images in vendor/xiaomi/emerald-images. Four kinds of
# changes, all made in place in the stock EROFS image so that everything else stays
# byte-identical (labels, owners, other files):
#  - bytes: a few bytes in one file. The stock images compress files with LZ4 into
#    one-block pclusters, so the pcluster holding the bytes is decompressed, changed and
#    compressed back into the same block (it must still fit). Files smaller than a block
#    may instead be stored uncompressed right after their inode (flat inline layout); those
#    are changed in place.
#  - file: the whole content of one file. The new content is appended uncompressed after
#    the last block of the filesystem and the file's inode is switched to it (flat plain
#    layout, new size and block address); the superblock gets the new block count and
#    checksum. The old data blocks are left unused.
#  - append: text added at the end of one file; the stock content plus the text is then
#    written as with file.
#  - add: a new file. Its inode (compact, the SELinux label in an inline xattr) and its data
#    are appended uncompressed after the last block, and the parent directory is written
#    again with the new entry the same way (flat plain layout, its old blocks left unused);
#    the superblock gets the new block and inode counts and checksum.
# The AVB hashtree footer is then rebuilt with the stock parameters (checked first: rebuilt
# on the unchanged data it must give back the stock image byte for byte). The partition
# size grows only if the data no longer fits.
#
# Usage: ./patch-images.py   (after extract-images.sh)
# Needs dump.erofs and fsck.erofs (erofs-utils), liblz4, external/avb/avbtool.py and fec
# (out/host).
#

import ctypes
import filecmp
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys

MY_DIR = os.path.dirname(os.path.abspath(__file__))
ANDROID_ROOT = os.path.normpath(os.path.join(MY_DIR, "../../.."))
IMAGES_DIR = os.path.join(ANDROID_ROOT, "vendor/xiaomi/emerald-images")
AVBTOOL = os.path.join(ANDROID_ROOT, "external/avb/avbtool.py")
HOST_BIN = os.path.join(ANDROID_ROOT, "out/host/linux-x86/bin")

BLOCK = 4096
SB_OFFSET = 1024

# image -> (output, [("bytes", path in the image, file offset, stock bytes, new bytes),
#                    ("file", path in the image, new content (from ANDROID_ROOT), its sha256) or
#                    ("append", path in the image, text, sha256 of the stock content + text) or
#                    ("add", path in the image, content (from ANDROID_ROOT), its sha256, mode,
#                     uid, gid, SELinux label)])
PATCHES = {
    "vendor.img": ("vendor.patched.img", [
        # The fingerprint HAL runs FodEngineCore::init() twice at start: from the
        # XiaomiFingerprint constructor and again from main. Only the looper is guarded;
        # TouchFeatureCtl and DisplayFeatureCtl are initialized again and FodSensorMonitor
        # is created again. The first display monitor thread exits and leaves its
        # /dev/mi_display/disp_feature client registered for Fod and Brightness_clone
        # events with nobody reading it. Its queue fills up and the kernel logs
        # "Insufficient space" on every backlight change. Drop the second call.
        ("bytes", "/bin/hw/android.hardware.biometrics.fingerprint-service.odm", 0x9058,
         "2e1f0094",  # bl FodEngineCore::init()
         "1f2003d5"),  # nop
        # The stock vendor runs the AOSP example health HAL (V4). It passes the charge counter
        # of the Xiaomi fuel gauge on as it is, in mAh where Android expects uAh (Settings
        # showed "2 mAh"), and the stock maximum charging current and voltage on every port
        # (12.4 A x 11 V on a PC port too: "fast charging" on any cable). Ours from LineageOS
        # hardware/mediatek can handle both; see prebuilts/health/README.md.
        ("file", "/bin/hw/android.hardware.health-service.example",
         "device/xiaomi/emerald/prebuilts/health/android.hardware.health-service.mediatek",
         "0697e445da189c60aac3801279fef0d5ac9d0dabb7d659da148671a83f11ef84"),
        # Ours serves V5; declare it (the stock fragment says 4).
        ("bytes", "/etc/vintf/manifest/android.hardware.health-service.example.xml", 0xed,
         "34",  # "4"
         "35"),  # "5"
        # Its options for this fuel gauge, read from vendor properties: the charge counter is
        # in mAh; the maximum current and voltage do not depend on the charger, so report
        # standard USB ports as 500 mA at 5 V and chargers by their negotiated power; the state
        # of health is in the fuel gauge node bms/soh.
        # Then the switch of the Xiaomi drop recorder in citsensorservice: it keeps the
        # collide_detect sensor (a wake-up sensor) at 100 Hz all the time to log falls for
        # after-sales diagnostics in /mnt/vendor/persist/sensors; it is the sensor's only client.
        ("append", "/build.prop",
         "# Health HAL options (device/xiaomi/emerald patch-images.py)\n"
         "ro.vendor.health.charge_counter_in_mah=true\n"
         "ro.vendor.health.usb_max_is_static=true\n"
         "ro.vendor.health.state_of_health_path=/sys/class/power_supply/bms/soh\n"
         "# Xiaomi drop recorder off: no 100 Hz collide_detect sensor (device/xiaomi/emerald patch-images.py)\n"
         "persist.vendor.debug.collision.disable=true\n"
         "# Dolby: the stock HAL bypasses DAP processing on an \"extremely small\" pregain and latches that\n"
         "# flag at boot, so DAP never processes and the profile switch is inaudible (device/xiaomi/emerald\n"
         "# patch-images.py, B11). The property defaults to 1; 0 turns the latch off.\n"
         "ro.vendor.dolby.dap_bypassed_on_tiny_volume=0\n",
         "c3688853aa3d91f71b9cecafbb04bbee49a7df4cbc49ad41648010d750ca5b81"),
        # The health HAL reads the state of health of the fuel gauge from bms/soh (the path is
        # set in build.prop above), so it may search the bms directory and read that one file,
        # labeled on its own. bms is type Battery and must not count as a second battery: its
        # other files, type among them, stay unreadable, and libbatterymonitor reads the type of
        # every power supply on each update, so do not audit that denial. init compiles the
        # split policy at every boot (the stock precompiled policy does not match our system),
        # so the vendor cil is used.
        # Then the domain of the LineageOS charging control service added below:
        # device/lineage/sepolicy/common/vendor/hal_lineage_health_default.te written as the
        # stock cil writes its HALs (the hal_lineage_health attributes and service type are in
        # the LineageOS system_ext policy), and the charging switch it turns off and on.
        # Then the domain of our LiveDisplay service added below (livedisplay/): a server of
        # hal_lineage_livedisplay (attributes, service type and clients are in the LineageOS
        # system_ext policy), a client of the MediaTek PQ HAL, and the property that keeps the
        # display mode.
        ("append", "/etc/selinux/vendor_sepolicy.cil",
         "(allow hal_health_default sysfs_bms_device (dir (search)))\n"
         "(dontaudit hal_health_default sysfs_bms_device (file (read open getattr)))\n"
         "(type sysfs_bms_soh)\n"
         "(roletype object_r sysfs_bms_soh)\n"
         "(typeattributeset fs_type (sysfs_bms_soh))\n"
         "(typeattributeset sysfs_type (sysfs_bms_soh))\n"
         "(genfscon sysfs \"/devices/platform/soc/11f00000.i2c/i2c-7/7-0055/power_supply/bms/soh\" "
         "(u object_r sysfs_bms_soh ((s0) (s0))))\n"
         "(allow hal_health_default sysfs_bms_soh (file (read getattr open)))\n"
         "(type hal_lineage_health_default)\n"
         "(roletype object_r hal_lineage_health_default)\n"
         "(type hal_lineage_health_default_exec)\n"
         "(roletype object_r hal_lineage_health_default_exec)\n"
         "(typeattributeset domain (hal_lineage_health_default))\n"
         "(typeattributeset halserverdomain (hal_lineage_health_default))\n"
         "(typeattributeset hal_lineage_health_server (hal_lineage_health_default))\n"
         "(typeattributeset hal_lineage_health (hal_lineage_health_default))\n"
         "(typeattributeset file_type (hal_lineage_health_default_exec))\n"
         "(typeattributeset exec_type (hal_lineage_health_default_exec))\n"
         "(typeattributeset vendor_file_type (hal_lineage_health_default_exec))\n"
         "(allow init_202504 hal_lineage_health_default_exec "
         "(file (read getattr map execute open)))\n"
         "(allow init_202504 hal_lineage_health_default (process (transition)))\n"
         "(allow hal_lineage_health_default hal_lineage_health_default_exec "
         "(file (read getattr map execute open entrypoint)))\n"
         "(dontaudit init_202504 hal_lineage_health_default (process (noatsecure)))\n"
         "(allow init_202504 hal_lineage_health_default (process (siginh rlimitinh)))\n"
         "(typetransition init_202504 hal_lineage_health_default_exec process "
         "hal_lineage_health_default)\n"
         "(allow hal_lineage_health_default servicemanager_202504 (binder (call transfer)))\n"
         "(allow servicemanager_202504 hal_lineage_health_default (binder (transfer)))\n"
         "(allow hal_lineage_health_default servicemanager_202504 (fd (use)))\n"
         "(allow hal_lineage_health_default sysfs_battery_supply (dir (search)))\n"
         "(allow hal_lineage_health_default sysfs_battery_supply "
         "(file (ioctl read write getattr lock append map open watch watch_reads)))\n"
         "(type hal_lineage_livedisplay_emerald)\n"
         "(roletype object_r hal_lineage_livedisplay_emerald)\n"
         "(type hal_lineage_livedisplay_emerald_exec)\n"
         "(roletype object_r hal_lineage_livedisplay_emerald_exec)\n"
         "(typeattributeset domain (hal_lineage_livedisplay_emerald))\n"
         "(typeattributeset halserverdomain (hal_lineage_livedisplay_emerald))\n"
         "(typeattributeset hal_lineage_livedisplay_server (hal_lineage_livedisplay_emerald))\n"
         "(typeattributeset hal_lineage_livedisplay (hal_lineage_livedisplay_emerald))\n"
         "(typeattributeset file_type (hal_lineage_livedisplay_emerald_exec))\n"
         "(typeattributeset exec_type (hal_lineage_livedisplay_emerald_exec))\n"
         "(typeattributeset vendor_file_type (hal_lineage_livedisplay_emerald_exec))\n"
         "(allow init_202504 hal_lineage_livedisplay_emerald_exec "
         "(file (read getattr map execute open)))\n"
         "(allow init_202504 hal_lineage_livedisplay_emerald (process (transition)))\n"
         "(allow hal_lineage_livedisplay_emerald hal_lineage_livedisplay_emerald_exec "
         "(file (read getattr map execute open entrypoint)))\n"
         "(dontaudit init_202504 hal_lineage_livedisplay_emerald (process (noatsecure)))\n"
         "(allow init_202504 hal_lineage_livedisplay_emerald (process (siginh rlimitinh)))\n"
         "(typetransition init_202504 hal_lineage_livedisplay_emerald_exec process "
         "hal_lineage_livedisplay_emerald)\n"
         "(allow hal_lineage_livedisplay_emerald servicemanager_202504 (binder (call transfer)))\n"
         "(allow servicemanager_202504 hal_lineage_livedisplay_emerald (binder (call transfer)))\n"
         "(allow hal_lineage_livedisplay_emerald servicemanager_202504 (fd (use)))\n"
         "(typeattributeset hal_mtk_pq_client (hal_lineage_livedisplay_emerald))\n"
         "(type vendor_livedisplay_prop)\n"
         "(roletype object_r vendor_livedisplay_prop)\n"
         "(typeattributeset property_type (vendor_livedisplay_prop))\n"
         "(typeattributeset vendor_property_type (vendor_livedisplay_prop))\n"
         "(typeattributeset vendor_internal_property_type (vendor_livedisplay_prop))\n"
         "(allow hal_lineage_livedisplay_emerald property_socket_202504 (sock_file (write)))\n"
         "(allow hal_lineage_livedisplay_emerald init_202504 (unix_stream_socket (connectto)))\n"
         "(allow hal_lineage_livedisplay_emerald vendor_livedisplay_prop "
         "(property_service (set)))\n"
         "(allow hal_lineage_livedisplay_emerald vendor_livedisplay_prop "
         "(file (read getattr map open)))\n"
         # B3/B4: the stock vendor policy keeps ChargerLogger (hal_misys_vendor_default) from appending its
         # CSV in /data/vendor/bsplog/charge_logger (vendor_data_file), mtk_hal_power from writing boost in
         # sysfs_therm, and mi_thermald from searching disp-DSI-0 (vendor_sysfs_displayfeature): 175, 7 and
         # 12 denials in 36 minutes on 2.21. All three are stock types, nothing new is labeled, and the
         # rest of the compiled policy is unchanged (checked offline with secilc, see the comment above).
         "(allow hal_misys_vendor_default vendor_data_file (file (append)))\n"
         "(allow mtk_hal_power sysfs_therm (file (write)))\n"
         "(allow mi_thermald vendor_sysfs_displayfeature (dir (search)))\n"
         # B4 follow-up: with the search allowed, the daemon gets to the file and reads the brightness
         # clone (1 denial a day on 2.22). Same stock types as above.
         "(allow mi_thermald vendor_sysfs_displayfeature (file (read open getattr)))\n",
         "d922f387dafeda2978baaccfe0def355d1db6effe1c6fc4181a91dcaaf6435f6"),
        ("append", "/etc/selinux/vendor_file_contexts",
         "/(vendor|system/vendor)/bin/hw/vendor\\.lineage\\.health-service\\.default "
         "u:object_r:hal_lineage_health_default_exec:s0\n"
         "/(vendor|system/vendor)/bin/hw/vendor\\.lineage\\.livedisplay-service\\.emerald "
         "u:object_r:hal_lineage_livedisplay_emerald_exec:s0\n",
         "15bbf1a2edb6202d51e89ada1affd15197dbe85b291545f3044751f4ebc4978f"),
        ("append", "/etc/selinux/vendor_property_contexts",
         "persist.vendor.livedisplay.mode u:object_r:vendor_livedisplay_prop:s0 exact int\n",
         "47259812761cb1d0cd6c0a49e00b19e16cd85f9375f60452a337e0ba44795761"),
        # LineageOS charging control (Settings > Battery > Charging control): the
        # vendor.lineage.health service of hardware/lineage/interfaces, built for
        # battery/input_suspend (toggle mode only, BoardConfig.mk); see prebuilts/lineage-health.
        # The stock vendor has no vendor.lineage.health-V2-ndk, so it is added too.
        ("add", "/bin/hw/vendor.lineage.health-service.default",
         "device/xiaomi/emerald/prebuilts/lineage-health/vendor.lineage.health-service.default",
         "cca12c0ec3eedfa83bd636e2915b2aeb8a76feda5dfeb20da4f1f8a2342c1e6b",
         0o755, 0, 2000, "u:object_r:hal_lineage_health_default_exec:s0"),
        ("add", "/lib64/vendor.lineage.health-V2-ndk.so",
         "device/xiaomi/emerald/prebuilts/lineage-health/vendor.lineage.health-V2-ndk.so",
         "5bac69723a4956048f80eb9956e257f6f1627353638af187800e1a0dafe9705d",
         0o644, 0, 0, "u:object_r:vendor_file:s0"),
        ("add", "/etc/init/vendor.lineage.health-service.default.rc",
         "hardware/lineage/interfaces/health/aidl/default/"
         "vendor.lineage.health-service.default.rc",
         "862824d2fde5916d0f9390e861faf05eaa0984279f61301e3573d04e43b7c2d0",
         0o644, 0, 0, "u:object_r:vendor_configs_file:s0"),
        ("add", "/etc/vintf/manifest/vendor.lineage.health-service.default.xml",
         "hardware/lineage/interfaces/health/aidl/default/"
         "vendor.lineage.health-service.default.xml",
         "c2df31bb5485765f557a479c5cbd0bf94ab36cb9757868ee049cea33e3d02020",
         0o644, 0, 0, "u:object_r:vendor_configs_file:s0"),
        # LiveDisplay (color profiles, picture adjustment, color calibration, reading mode) in the
        # display's CCORR and COLOR blocks instead of a GPU color matrix; see livedisplay/service.cpp
        # and prebuilts/livedisplay.
        ("add", "/bin/hw/vendor.lineage.livedisplay-service.emerald",
         "device/xiaomi/emerald/prebuilts/livedisplay/vendor.lineage.livedisplay-service.emerald",
         "57f3b4788c16c29959e7ff866e944b157e247d7447a1a7873a83407c58aa594f",
         0o755, 0, 2000, "u:object_r:hal_lineage_livedisplay_emerald_exec:s0"),
        ("add", "/etc/init/vendor.lineage.livedisplay-service.emerald.rc",
         "device/xiaomi/emerald/livedisplay/vendor.lineage.livedisplay-service.emerald.rc",
         "0c0b122d7af24e9b16b72b98e4db4aa40f8566e4308e33b2b7de79fd7ec4c850",
         0o644, 0, 0, "u:object_r:vendor_configs_file:s0"),
        ("add", "/etc/vintf/manifest/vendor.lineage.livedisplay-service.emerald.xml",
         "device/xiaomi/emerald/livedisplay/vendor.lineage.livedisplay-service.emerald.xml",
         "9d70bb8ca832d933e1a618ae98250bfc50ab452f2025418fa4389893f7f3d8d6",
         0o644, 0, 0, "u:object_r:vendor_configs_file:s0"),
        # The stock camcorder profiles stop at 1080p, so Aperture offers no 1440p although the
        # main camera streams 2560x1440 at 30 fps. Ours is the stock file with a QHD profile for
        # camera 0 (H.264 50 Mbit/s, AAC as the others) that is also its "high" profile, and
        # without the 1080p profile of camera 3 (macro, 1600x1200 sensor): Aperture closed when
        # it started a 1080p macro video.
        ("file", "/etc/media_profiles_V1_0.xml",
         "device/xiaomi/emerald/configs/media/media_profiles_V1_0.xml",
         "44ca63c22738b7e02ac611c4736e57223f5f362228e61e4f07b21a873e1959e6"),
        # vold reads the storage lifetime (Settings > Device diagnostics > Storage) from the
        # health descriptor of the storage host named by the sysfs_path option, which the stock
        # fstab does not set: ours is the stock one with the UFS host on /data. The vendor
        # ramdisk (first stage mount, recovery) gets the same file.
        ("file", "/etc/fstab.mt6789",
         "device/xiaomi/emerald/rootdir/etc/fstab.mt6789",
         "d03505648738dc06bf936c065ff7d731696ba819e02881d939de850050232300"),
    ]),
    "vendor_dlkm.img": ("vendor_dlkm.patched.img", [
        # LVTS (CPU, GPU and SoC thermal sensors) loses power in s2idle and the stock
        # module has empty suspend/resume callbacks, so every LVTS zone reads invalid
        # after the first sleep. Ours re-initializes LVTS on resume; source and build
        # notes in device/xiaomi/emerald-kernel/modules/soc_temp_lvts.
        ("file", "/lib/modules/soc_temp_lvts.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/soc_temp_lvts.ko",
         "acb689596ea729af692a168dd87536327be444fb6a11eea793ab5e39945c0cc7"),
        # Display stack P2 (B130): display core and panels in vendor_ramdisk are built from
        # tanzanite sources with tanzanite ABI, so mtk_disp_sec must be ours (its import of
        # mtk_fb_get_sec_id changed CRC); backlight_cooling is the same source build.
        # Sources, build and checks: device/xiaomi/emerald-kernel/modules/display_stack.
        ("file", "/lib/modules/backlight_cooling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/backlight_cooling.ko",
         "6bc2bfb28ce3ffcb237fc08ff2197f6879877c9cd72c8d9fa1a5e363faa07cb6"),
        ("file", "/lib/modules/mtk_disp_sec.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_disp_sec.ko",
         "f76ec061cf0cf12cb4247d930297858c5617aae5edbe50d1b061595dbb06a4dc"),
        # thermal_interface from the tanzanite 6.12 source (emerald 305 stock logged missing
        # thermal zones every 3 s/10 s); source and ABI check: modules/thermal_interface.
        ("file", "/lib/modules/thermal_interface.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal_interface.ko",
         "083a789f85cd4fd8c8ca33ea21b3fba27c7c31eddd890a7c8a21d920c803e4e1"),
        # Touch FT3683G from the emerald510 (5.10) source, adapted to 6.12 and the stock 305
        # xiaomi_touch ABI (B133): tanzanite's driver lacked fts_gesture_switch and did not
        # enable FOD. Source, build and checks: modules/touch/FT3683G.
        ("file", "/lib/modules/ft3683g.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ft3683g.ko",
         "b85f640e1b7efc8466ea650bda7b11eac5789b79986c684bcd820015cf6c208b"),
        # B02 (25.12): audio_ipi, mt6358-accdet, ts_scp_common, tui-common and xiaomi
        # rebuilt from the tanzanite 6.12 sources. xiaomi must use the stock 305
        # xiaomi_touch.h ABI (Touch_Mode_NUM=42, same as ft3683g above), otherwise the
        # touch_mode/setModeValue offsets break FOD. Sources, build and checks:
        # modules/b02_rest. (clk-mt6789-audiosys is in vendor_ramdisk, packed by the build.)
        ("file", "/lib/modules/audio_ipi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/audio_ipi.ko",
         "de27503943190f4564712e987bb0a50c2ef8749cb94bb18218c5990adf094bb2"),
        ("file", "/lib/modules/mt6358-accdet.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mt6358-accdet.ko",
         "3af8d12f1d44b60e7ffd97d9bd7e268a8099174a2869bacb4a1abcc06a10ddf0"),
        ("file", "/lib/modules/ts_scp_common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ts_scp_common.ko",
         "ce6aa47ad8cfd194ed041fc98c2e4e222a0f016bb15cbec3f4d7a23c667f4f03"),
        ("file", "/lib/modules/tui-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/tui-common.ko",
         "316f72cf356749996f557215c62ab1ebaeeb067bfc63827ce325f976436fd0ee"),
        ("file", "/lib/modules/xiaomi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/xiaomi.ko",
         "f43afb98fe88418d4bd1cbbe8a2e97ba8b3e9a1e35cc9088525a9f81ac6937ab"),
        # B03 (25.12): audio wave — 11 modules rebuilt from sources (tanzanite 6.12 and
        # emerald510 awinic, adapted to stock 305 imports/kCFI/CRC; mtk-afe-external is
        # in vendor_ramdisk, packed by the build). Sources, patches, build and checks:
        # modules/audio_b03. All 12 verified against stock (imports, kCFI real diffs 0,
        # exports CRCs patched to stock, depends equal).
        ("file", "/lib/modules/mt6789-mt6366.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mt6789-mt6366.ko",
         "4b6595bae8f5c1d6f0b5ca41a46ddb9e8caecd41451c48ada0bd560aba8e0e77"),
        ("file", "/lib/modules/mtk-btcvsd.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-btcvsd.ko",
         "b17b4053046bcbcab7a23dac610a3c58df14ed0b3a2fc8db5b4a96dbb29ddea2"),
        ("file", "/lib/modules/mtk-scp-audiocommon.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-audiocommon.ko",
         "ab31a5f648db3adf7e5bd5f80d4d1033c189bda6676e46ce494d83e15f06be92"),
        ("file", "/lib/modules/mtk-scp-ultra.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-ultra.ko",
         "d18dfd0a1487b7aec15e9095df9755a8ee571b1b9c023b64032fe8d85ca96331"),
        ("file", "/lib/modules/mtk-scp-vow.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-vow.ko",
         "bd09480be1afd143664ea51463ec81e921530adcaca3a9981421560cd1c74e43"),
        ("file", "/lib/modules/mtk-sp-spk-amp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-sp-spk-amp.ko",
         "3aa5dedd351b96037fd5539f6fa35e3b5d738e66aca1dd49fa35fc9ab8d33812"),
        ("file", "/lib/modules/richtek_spm_cls.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/richtek_spm_cls.ko",
         "cd8b4c30b420057f3a61048e77ff1e44212af7767d43f54d7ac4489e2feb4e2d"),
        ("file", "/lib/modules/snd-soc-audiodsp-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-audiodsp-common.ko",
         "3d8232ec9995d3ae14a42261a1a6a09c3458a3bf0d9dbe348d0655fc465b7168"),
        ("file", "/lib/modules/snd-soc-aw87xxx.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-aw87xxx.ko",
         "853dcaeef5de200aa8487110176b2f2828bc2171eb5ec867530d280a9b1968dc"),
        ("file", "/lib/modules/snd-soc-mt6366.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mt6366.ko",
         "91fffc0fac75ec8dbc5cc448112b1644104d4d44cebf82ade310d1ce68d7a14b"),
        ("file", "/lib/modules/snd-soc-mt6789-afe.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mt6789-afe.ko",
         "7be6afcea41fe408459f0a2fceb1c89a7efed8955134c8e0cce11b4950f8fdfe"),
        # B04 (25.12): thermal-sensors/audio wave — 8 modules rebuilt from the tanzanite
        # 6.12 sources, adapted to stock 305 imports/kCFI/CRC (kfifo_buf,
        # industrialio-triggered-buffer, mt635x-auxadc are in vendor_ramdisk and
        # switch_class in both; packed by the build). Sources, patches, build and checks:
        # modules/b04. All 12 verified against stock (imports, kCFI real diffs 0, exports
        # CRCs patched to stock, depends equal).
        ("file", "/lib/modules/board_temp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/board_temp.ko",
         "2658e34f724bfae5fa6fb8fac37cd958b9226b8f984c4c91cdd10627d2ac2eac"),
        ("file", "/lib/modules/ccci_auxadc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_auxadc.ko",
         "bedc1ac000394e68df5ee4c2c761e896395850447f28a934b5f9552928fc30eb"),
        ("file", "/lib/modules/md_cooling_all.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/md_cooling_all.ko",
         "72a152cc57368ac5ca1b2755d63bcf7de1e99edd727455e796ec9b43036389e2"),
        ("file", "/lib/modules/mi_thermal_message.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mi_thermal_message.ko",
         "8ffb8cb95cce9d310ff81142e38539cf80a010ddf98752545989523e5de41f9f"),
        ("file", "/lib/modules/snd-soc-mtk-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mtk-common.ko",
         "fdedce32a85117c4389681c0a0bf41e969ca76afbf14848e349111842563e718"),
        ("file", "/lib/modules/snd-soc-mtk-scp-ultra.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mtk-scp-ultra.ko",
         "f18f49680fa35a3f9f0eec7132d1d3dddfca4c8516237cb329ee9e401a8fefed"),
        ("file", "/lib/modules/snd-soc-rt5512.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-rt5512.ko",
         "ec021260e8e1bfaded3855e854a3ae014d7bff2dfa3e7d184c53122d0b60efd8"),
        ("file", "/lib/modules/snd-soc-tfa98xx.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-tfa98xx.ko",
         "a4d02e7b949ce9c39b26676968a9b12228f23400fdd4f877414d44573fc46156"),
        ("file", "/lib/modules/switch_class.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/switch_class.ko",
         "a695b55ff3f86663b6c2ffe492e526b87406f8638caba55f083180bfa9152b9c"),
        # B05 (25.12): PMIC/regulators/thermal-sensors wave — 3 modules rebuilt from the
        # tanzanite 6.12 sources, adapted to stock 305 imports/kCFI/CRC (the other 9 modules:
        # extdev_io_class, leds-mtk, mt6358-regulator, mt6375-adc, mt6375-auxadc,
        # mt6577_auxadc, mtk-dvfsrc-regulator, mtk-pmic-keys, regulator-vibrator are in
        # vendor_ramdisk, packed by the build). Sources, build and checks: modules/b05.
        # All 12 verified against stock (imports, kCFI real diffs 0, exports CRCs patched
        # to stock, depends equal).
        ("file", "/lib/modules/pmic_temp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/pmic_temp.ko",
         "024340d099dd0c31bedab7511f78977c8601afb84dee739dff2914aed7a5561d"),
        ("file", "/lib/modules/thermal-generic-adc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal-generic-adc.ko",
         "4eeaa418dc81114df2df0510aa0647046f9c10df7ed14db22c5646b7dcfbc2c0"),
        ("file", "/lib/modules/thermal_trace.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal_trace.ko",
         "ebf03c818645f4cea7a819ffc58cc4c6525b0d6f3ae7077a219af9795e29ff03"),
        # B06 (25.12): clock/pwrap/pmic wave — clk-disable-unused rebuilt from the tanzanite
        # 6.12 source (the other 11 modules: clk-bringup, clk-chk-mt6789, clk-common,
        # clk-dbg-mt6789, clk-fmeter-mt6789, clk-mt6789, clk-mt6789-bus, mtk-pmic-wrap,
        # pmic_lbat_service, pmic_lvsys_notify, rt5133-regulator are in vendor_ramdisk,
        # packed by the build). Sources, build and checks: modules/b06. All 12 verified
        # against stock (imports, kCFI real diffs 0, exports CRCs patched to stock,
        # depends equal).
        ("file", "/lib/modules/clk-disable-unused.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/clk-disable-unused.ko",
         "df273a10901d10345a98e1173f517f07e656a4d64cb7900621f300e347805e8d"),
        # B07 (25.12): clock/mmc wave — fhctl rebuilt from the tanzanite 6.12 source
        # (the other 11 modules: clk-mt6789-cam, clk-mt6789-i2c, clk-mt6789-img,
        # clk-mt6789-impen, clk-mt6789-mfgcfg, clk-mt6789-mmsys, clk-mt6789-vcodec,
        # cqhci, mtk-mmc, mtk-mmc-dbg, pd-chk-mt6789 are in vendor_ramdisk, packed by
        # the build). Sources, build and checks: modules/b07. 11 modules verified OK;
        # fhctl RISK only in modinfo depends (mcupm vs stale mcupm_v3 in stock) and 4
        # extra local functions — imports, CRC and kCFI real diffs are equal.
        ("file", "/lib/modules/fhctl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/fhctl.ko",
         "c8a231b56e9f882b247da3122b6d3834c55fe5f55d1c05913b1bb0cce70e697c"),
        # B08 (25.12): USB/UFS wave — these 7 modules in vendor_dlkm are rebuilt from the
        # tanzanite 6.12 sources; the other 5 (musb_hdrc, musb_main, phy-mtk-ufs,
        # ufs-mediatek-dbg, ufs-mediatek-mod) are in vendor_ramdisk, packed by the build.
        # Sources, build and checks: modules/b08. All 7 vendor_dlkm modules verified OK
        # (imports, kCFI real diffs 0, exports CRCs patched to stock, depends equal);
        # ufs-mediatek-mod (vendor_ramdisk) is RISK only in an extra strncpy import /
        # depends order / local functions (real diffs 0).
        ("file", "/lib/modules/c2k_usb.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb.ko",
         "dca8a125fdf91cffe9d997b83a7e2adac48fd64e23df27dcca3269c157238506"),
        ("file", "/lib/modules/c2k_usb_f_via_atc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_atc.ko",
         "198e0861fceb9c2f7dd87304e057c51e1cc2806e3e3568555f7134f5faea3d87"),
        ("file", "/lib/modules/c2k_usb_f_via_ets.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_ets.ko",
         "034dddc8ca12f3dfcae70c3763b795e37bbe84461143a47b33f317913fdb2305"),
        ("file", "/lib/modules/c2k_usb_f_via_modem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_modem.ko",
         "9a75dd6ac8525bef925106a2d6d31ce1c860fc5a24d40680c6a9424edd2a689e"),
        ("file", "/lib/modules/mtk_u_ether.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_u_ether.ko",
         "85a027bd63311d91c6324ecbf3e8e4d5f09b1412ec0576e49caa9c003972204e"),
        ("file", "/lib/modules/mtk_usb_f_rndis.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_usb_f_rndis.ko",
         "ed3d64e7406ed052ceef9a9ec09009ae87ba3514b0e02bdef2988bfe8670ad1a"),
        ("file", "/lib/modules/musb_boost.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/musb_boost.ko",
         "1781a29bd30e5a6c0680bcd36e872a7d7acd85e4a0ea7ebd9c4a39c7200b6c93"),
        # B09 (25.12): IOMMU/TCPC/USB wave — iommu_gz in vendor_dlkm; the other 11
        # (iommu_debug, pd_dbg_info, phy-generic, rt_pd_manager, rt-regmap, tcpc_ba41a,
        # tcpc_class, tcpci_late_sync, tcpc_nu6601, tcpc_sc660x, usb_meta) are in
        # vendor_ramdisk, packed by the build. Sources, build and checks: modules/b09.
        # All 12 modules verified OK (imports, kCFI real diffs 0, exports CRCs patched
        # to stock, depends equal); tcpc_class/ba41a/sc660x carry the stock
        # tcpci_pd_reset/rt1711_pd_reset backport (main_chg imports tcpci_pd_reset).
        ("file", "/lib/modules/iommu_gz.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/iommu_gz.ko",
         "fa04dc0e9f7aec949fea41e9b71f0596c080c0d98c2c66e4e36524994b41ec3f"),
        # B10 (25.12): connectivity/IOMMU/interconnect wave — 4 modules in vendor_dlkm;
        # the other 8 (iommu_secure, mmqos-common, mmqos-mt6789, mmqos_wrapper, mtk-emi,
        # mtk-icc-core, mtk_iommu, mtk_iommu_util) are in vendor_ramdisk, packed by the
        # build. Sources, build and checks: modules/b10. All 12 verified OK (imports,
        # kCFI real diffs 0, exports CRCs patched to stock, depends equal).
        ("file", "/lib/modules/bt_drv_connac1x.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/bt_drv_connac1x.ko",
         "a5feff69ebbb60211831c705c8eb686e1fcfb9e5b5a0ee42ab7c1bfbc9cbe770"),
        ("file", "/lib/modules/connadp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/connadp.ko",
         "79f2fd2f95339a95ebfdbdb6c12190108bc48de868cf63133216f564a36de5a7"),
        ("file", "/lib/modules/connfem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/connfem.ko",
         "fe7fbc2c1fe3035968616ac231f2581c404a4006ccae21a36e897e2eb2547860"),
        ("file", "/lib/modules/iommu_test.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/iommu_test.ko",
         "8e453814f05d6d89da0b54a65f379ac67f4515378cb53aeb54713f38b10fb2c6"),
        # B11 (25.12): camera/connectivity/wlan wave — all 12 modules in vendor_dlkm.
        # Sources, build and checks: modules/b11. All 12 verified OK (imports 100 %,
        # kCFI real diffs 0, exports CRCs patched to stock, depends equal).
        ("file", "/lib/modules/cam_qos.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cam_qos.ko",
         "01d1abf6a6ceced7ff14486532847f15583fb177b990ecb7d52da619dbce08bd"),
        ("file", "/lib/modules/camera_dip_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_dip_isp6s.ko",
         "a74024418ba6f0abd9af3e2c27ee2cac3406bd88ad550a6de5221010969b3ad1"),
        ("file", "/lib/modules/camera_fdvt_isp51.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_fdvt_isp51.ko",
         "a7c994811967b144b4d5e8d80e87179ac6482b832ab9a144bfd8db941523292e"),
        ("file", "/lib/modules/camera_isp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_isp.ko",
         "cb2edcf191af04bfe7931f4fe9c3327df61896354d175f5c70f7f5f060aebb47"),
        ("file", "/lib/modules/fmradio_drv_mt6631_6635.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/fmradio_drv_mt6631_6635.ko",
         "1eb5e183c2aa58ed7a4f6280f50ed1523663c1d8b4c4f05aafbb6c36897d0d03"),
        ("file", "/lib/modules/gps_drv_stp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gps_drv_stp.ko",
         "90f29c5696a2124eaa0a658a318aef7a0a925839f548b730787b19f3c86ba934"),
        ("file", "/lib/modules/gps_pwr.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gps_pwr.ko",
         "ae110986ec78cb92202d8ab5e7d9db8659978224d4f48572d3b5b0fe4f283b8b"),
        ("file", "/lib/modules/mac80211.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mac80211.ko",
         "17e2cae4a6aff219f63f0e56d9aa03f58b9496ef2df12f6e8a6c3549acbcfae7"),
        ("file", "/lib/modules/mddp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mddp.ko",
         "1d56e2f9c08712132bd95c8790c6a4f3020c3ece7be36700c1bc8df09b4b91a9"),
        ("file", "/lib/modules/wlan_drv_gen4m_6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wlan_drv_gen4m_6789.ko",
         "726b2a7b94ff88816b894a9e4c2cc41b9d38b6b48ba1cf5fe37285a4de6d1712"),
        ("file", "/lib/modules/wmt_chrdev_wifi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wmt_chrdev_wifi.ko",
         "1a31e9d80e71f840d697714d5f8b70c1079b05bfc17776a173099bf513aadb59"),
        ("file", "/lib/modules/wmt_drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wmt_drv.ko",
         "49698996ace61f8b86d89c12136ea6a198c998822bd828653198294bd09c94b3"),
        # B12 (25.12): camera/platform-mtk/display wave — 5 modules in vendor_dlkm;
        # the other 7 (cmdq_helper_inf, cmdq-platform-mt6789, device-apc-common,
        # device-apc-mt6789, drm_dma_helper, mtk-mml, mtk_sync) are in vendor_ramdisk,
        # packed by the build. Sources, build and checks: modules/b12. All 12 verified OK.
        ("file", "/lib/modules/camera_mem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_mem.ko",
         "004d75dfeeb4d607fb3f741a36cd16819437076e66c25693cd80f90b6eaa9461"),
        ("file", "/lib/modules/camera_rsc_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_rsc_isp6s.ko",
         "2faebe6e5565f305c856c6fa96118ad3a7a77c79f3ca4e5a4cbf37fe69d884a3"),
        ("file", "/lib/modules/cmdq-sec-drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cmdq-sec-drv.ko",
         "f8a87d9b48c7c5d68fa8f8a03846dad94b4b8e240bbd76a396fc694c418bf09b"),
        ("file", "/lib/modules/devmpu.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/devmpu.ko",
         "194a08898e5143c0a2fa266da395919eac9239960142c1194febaff323850247"),
        ("file", "/lib/modules/imgsensor_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/imgsensor_isp6s.ko",
         "7de37832a52c87f79e7fca36969d7d3fd1f462d2170ec188d0ed9a65cab55fc5"),
        # B01 (25.12): platform-mtk wave — 3 modules in vendor_dlkm (mtk-mbox is also
        # in vendor_ramdisk, as on stock); the other 10
        # (mt6789_dcm, mtk-cmdq-drv-ext, mtk_dcm, mtk-dvfsrc, mtk-mbox, mtk-mmdvfs,
        # mtk-scpsys, mtk-scpsys-bringup, mtk-scpsys-mt6789, mtk-socinfo) are in
        # vendor_ramdisk, packed by the build.
        # Sources, build and checks: modules/b01. 11 OK, mtk-cmdq-drv-ext RISK
        # only by depends name (stock build graph says device-apc-common-legacy;
        # the actual module in the image is device-apc-common).
        ("file", "/lib/modules/mtk-dvfsrc-start.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-dvfsrc-start.ko",
         "98606e3b5b8e21ac086d45eb8c8d35033d8f5da528f64b33f8117a6c6daab3fd"),
        ("file", "/lib/modules/mtk-mbox.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-mbox.ko",
         "84c790bc53fdb6087aca0b4197d77138f1537266553a3b4cd07964b03e43cbbd"),
        ("file", "/lib/modules/mtk-pm-domain-disable-unused.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-pm-domain-disable-unused.ko",
         "d8a2e2578e418b8c6f8e40e7cb9156315b05f6e5bfd1a3074b00fb593c30cf38"),
        # B02 (25.12): mtk-misc/platform-mtk wave — 6 modules in vendor_dlkm
        # (mtk_tinysys_ipi is also in vendor_ramdisk, as on stock); aee_aed,
        # aee_hangdet, aee_rs, blocktag, bootprof, cache-parity and mtk_tinysys_ipi
        # are in vendor_ramdisk, packed by the build.
        # Sources, build and checks: modules/b02. All 12 verified OK.
        ("file", "/lib/modules/adsp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/adsp.ko",
         "1c29beb121f16340ae5aeddf87d33eedb7913b39031ba9babec525640c819f05"),
        ("file", "/lib/modules/archcounter_timesync.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/archcounter_timesync.ko",
         "02039ac147814b8b116f3c50dd4002218344af32d13055774fd0bb5cd6183ab1"),
        ("file", "/lib/modules/atf_logger.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/atf_logger.ko",
         "9f5dfdcd66bc3ad40abb037e2fd79464b9e9b6b8a5c92753a15e69b7e0a12693"),
        ("file", "/lib/modules/btif_drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/btif_drv.ko",
         "a8e8614652f2422d7a690fbdc8d787c38f42f7f41d6a49afcb5fc571691a05c8"),
        ("file", "/lib/modules/camera_eeprom.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_eeprom.ko",
         "8b6de55ea1cc8dc8a41469b55a72e230612b9fc19029817ad69f56ce828d41e0"),
        ("file", "/lib/modules/mtk_tinysys_ipi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_tinysys_ipi.ko",
         "c5034f005a4f2a2998fc22a125b0dc985c58ff0aca10c55854a126b227528c06"),
        # B03 (25.12): mtk-misc wave (ccci/ccmni/clkbuf/cpudvfs/cpuqos/elliptic/
        # extcon) — 10 modules in vendor_dlkm; clkbuf and extcon-mtk-usb are in
        # vendor_ramdisk, packed by the build.
        # Sources, build and checks: modules/b03. 10 OK; ccci_util_lib and ccci_md_all
        # are RISK only by depends metadata (order mrdump,aee_aed vs aee_aed,mrdump;
        # names device-apc-common/mediatek_drm_v1 vs stock build-graph names
        # device-apc-common-legacy/mediatek-drm). ccci_md_all swtp-gpio/proc/input
        # patch ported from stock 305: imports 216/216, kCFI real-diff 0, exports 49/49.
        ("file", "/lib/modules/ccci_ccif.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_ccif.ko",
         "76b4f1afd7d968ecc9bab623b711817289ddd5943418307e945fd75f29f7b4b4"),
        ("file", "/lib/modules/ccci_dpmaif.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_dpmaif.ko",
         "5c1c7140ef5208bbb6a13fdf5088e58a40d271a26b6359685af8cea464b40ce5"),
        ("file", "/lib/modules/ccci_fsm_scp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_fsm_scp.ko",
         "f35a489f0cc99c92e4f82d481267893ba3df121bd4510bb49a831148b70053cd"),
        ("file", "/lib/modules/ccci_md_all.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_md_all.ko",
         "668461f3a22675060e97e7d83647f21cb418232c8e0908af5f67b538da410597"),
        ("file", "/lib/modules/ccci_util_lib.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_util_lib.ko",
         "04d5da1c8748e646a6178f96794f9ccc75f44c920df3dca1ea93d8f1ca02f804"),
        ("file", "/lib/modules/ccidvfs.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccidvfs.ko",
         "ddbc37967d5e1950c7d906472ad22350a90944fc26684da22ce25969e16758a1"),
        ("file", "/lib/modules/ccmni.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccmni.ko",
         "bfedf49837f3bb71ca2c0c3d971cdd78aa3578cf21b4549b13e783fea3c308ce"),
        ("file", "/lib/modules/cpudvfs.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cpudvfs.ko",
         "d3ff5e15c32068f2173eb00424502ad66f2bf737f7df550eaf54cddd1fd06722"),
        ("file", "/lib/modules/cpuqos_v3.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cpuqos_v3.ko",
         "10185a0031e93b2fc4022606efa50e87c8e51a3bc573ef89977ad8014ac96934"),
        ("file", "/lib/modules/elliptic-ultrasound.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/elliptic-ultrasound.ko",
         "294135d06a0ca6cc05f508cbb9a8336775c304f7dfc9807cbac89d8b52b714d2"),
        # B04 (26.12): mtk-misc wave (ffa/flashlight/geniezone/hf_manager/hqsys_misc) —
        # 10 modules in vendor_dlkm; ffa_v11 and hqsys_misc are in vendor_ramdisk, packed
        # by the build.
        # Sources, build and checks: modules/b04_misc. 12/12 OK (imports, kCFI, exports,
        # depends, modinfo); flashlight_id matches stock byte for byte.
        ("file", "/lib/modules/flashlight.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/flashlight.ko",
         "9359614d0461a836ce69294b4c32d520b2a2594b67efc1585df3fa75fe3675f7"),
        ("file", "/lib/modules/flashlights-mt6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/flashlights-mt6789.ko",
         "9e8a86ddf7c33bf2af6d8dee1f92084170468be1f5d16e0fac60647aaaa7ec18"),
        ("file", "/lib/modules/gz_ipc_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_ipc_mod.ko",
         "c8a0ff92fb970ceb3bb9cf61e9e5ca78ea128177000ed1a97a97d02fce6731d2"),
        ("file", "/lib/modules/gz_irq_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_irq_mod.ko",
         "4a3344beb7a0a2e9bad81a9bb35c2c07d102327cde687ea92cb8068700ccb258"),
        ("file", "/lib/modules/gz_log_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_log_mod.ko",
         "8de93283adb509b576871b9173ba7f7492beb4c9a42502e837e876c4bb90292c"),
        ("file", "/lib/modules/gz_main_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_main_mod.ko",
         "fa254f66e0cf12b8a6766c899810134bcb93f6b372a824486be54accb65753d9"),
        ("file", "/lib/modules/gz_trusty_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_trusty_mod.ko",
         "eee305a5e1427855382aca96115eb3cc975b28573911041fc754e87453f2564a"),
        ("file", "/lib/modules/gz_tz_system.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_tz_system.ko",
         "4759ffc0dc8d837eb19d0b5f36e7dd623e904702587e71e0c15da15146b3d952"),
        ("file", "/lib/modules/gz_virtio_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_virtio_mod.ko",
         "7ad359e5ae4b9db3be24b716289638fad3b44ddda16167b2e93b4ca23f2a8a87"),
        ("file", "/lib/modules/hf_manager.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/hf_manager.ko",
         "b059dca5440429d7c483a0adc515c33768a2b83bdacdc3a4646c1cf5e980a8ea"),
    ]),
}

lz4 = ctypes.CDLL("liblz4.so.1")


def die(msg):
    sys.exit(f"patch-images: {msg}")


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_sums(name):
    sums = {}
    path = os.path.join(MY_DIR, name)
    if os.path.exists(path):
        for line in open(path):
            if line.strip() and not line.startswith("#"):
                digest, image = line.split()
                sums[image] = digest
    return sums


def crc32c(data, crc=0xFFFFFFFF):
    """Raw CRC-32C update without the final inversion, as EROFS uses it."""
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc


def cat(image, path):
    return subprocess.run(["dump.erofs", "--cat", f"--path={path}", image], check=True,
                          capture_output=True).stdout


def footer_info(image):
    info = run("python3", AVBTOOL, "info_image", "--image", image)

    def field(name):
        m = re.search(rf"^\s*{name}:\s+(.+)$", info, re.M)
        if not m:
            die(f"{image}: no '{name}' in the AVB footer")
        return m.group(1).strip()

    # Only plain hashtree footers like the stock ones: anything else would come out different.
    if (field("Algorithm") != "NONE" or field("Rollback Index") != "0"
            or set(re.findall(r"^\s*Flags:\s+(\S+)$", info, re.M)) != {"0"}
            or field("Version of dm-verity") != "1"
            or field("Data Block Size") != f"{BLOCK} bytes"
            or field("Hash Block Size") != f"{BLOCK} bytes"
            or info.count("Hashtree descriptor:") != 1):
        die(f"{image}: unexpected AVB footer:\n{info}")
    args = ["--partition_name", field("Partition Name"),
            "--hash_algorithm", field("Hash Algorithm"),
            "--salt", field("Salt"),
            "--fec_num_roots", field("FEC num roots"),
            "--internal_release_string", field("Release String").strip("'")]
    for key, value in re.findall(r"^\s*Prop: (\S+) -> '(.*)'$", info, re.M):
        args += ["--prop", f"{key}:{value}"]
    return int(field("Image size").split()[0]), args


def partition_size(data_size, stock_size, args):
    """The stock size, or the smallest larger one the data and its footer fit in."""
    size = stock_size
    while True:
        out = run("python3", AVBTOOL, "add_hashtree_footer", "--calc_max_image_size",
                  "--partition_size", str(size), *args)
        if int(out) >= data_size:
            return size
        size += BLOCK


def read_sb(f):
    f.seek(SB_OFFSET)
    sb = bytearray(f.read(BLOCK - SB_OFFSET))
    if struct.unpack_from("<I", sb, 0)[0] != 0xE0F5E1E2:
        die("not an EROFS image")
    return sb


def sb_checksum(sb):
    plain = bytearray(sb)
    struct.pack_into("<I", plain, 4, 0)
    return crc32c(plain)


def nid_of(image, path):
    m = re.search(r"^NID: (\d+)", run("dump.erofs", f"--path={path}", image), re.M)
    if not m:
        die(f"{path}: not found")
    return int(m.group(1))


def extents(image, path):
    out = run("dump.erofs", "-e", f"--path={path}", image)
    return [tuple(int(x) for x in m) for m in re.findall(
        r"^\s*\d+:\s+(\d+)\.\.\s*(\d+) \|\s*\d+ :\s+(\d+)\.\.\s*(\d+) \|\s*(\d+)$", out, re.M)]


def inline_data(image, path):
    """Image offset and size of the data of a file stored whole after its inode, or None."""
    nid = nid_of(image, path)
    with open(image, "rb") as f:
        meta_blkaddr = struct.unpack_from("<I", read_sb(f), 40)[0]
        ipos = meta_blkaddr * BLOCK + nid * 32
        f.seek(ipos)
        inode = f.read(32)
    i_format, xattr_icount = struct.unpack_from("<HH", inode, 0)
    if (i_format >> 1) & 7 != 2:  # EROFS_INODE_FLAT_INLINE
        return None
    size = struct.unpack_from("<I", inode, 8)[0]
    if i_format & 1 or size >= BLOCK:
        die(f"{path}: only compact inline inodes of less than a block are handled")
    # erofs_xattr_ibody_header (12 bytes) and xattr_icount - 1 more 4-byte slots
    xattr_size = 12 + 4 * (xattr_icount - 1) if xattr_icount else 0
    return ipos + 32 + xattr_size, size


def patch_inline(image, path, pos, size, offset, old, new):
    if pos < BLOCK:
        die(f"{path}: inline data in block 0 is covered by the superblock checksum")
    with open(image, "r+b") as f:
        f.seek(pos)
        if f.read(size) != cat(image, path):
            die(f"{path}: inline data is not at {pos}")
        f.seek(pos + offset)
        found = f.read(len(old))
        if found != old:
            die(f"{path}+{offset:#x}: found {found.hex()}, expected {old.hex()}")
        f.seek(pos + offset)
        f.write(new)
    print(f"  {path}+{offset:#x}: {old.hex()} -> {new.hex()} (inline at {pos})")
    return [(pos + offset, pos + offset + len(new))]


def patch_bytes(image, path, offset, old, new):
    """Returns the changed byte ranges."""
    if len(new) != len(old):
        die(f"{path}+{offset:#x}: the new bytes must be as many as the old ones")
    inline = inline_data(image, path)
    if inline:
        pos, size = inline
        if offset + len(old) > size:
            die(f"{path}+{offset:#x}: past the end of the file")
        return patch_inline(image, path, pos, size, offset, old, new)
    for lstart, lend, pstart, pend, plen in extents(image, path):
        if lstart <= offset and offset + len(old) <= lend:
            break
    else:
        die(f"{path}+{offset:#x}: not inside one extent")
    if plen != BLOCK or pend - pstart != BLOCK:
        die(f"{path}: pcluster at {pstart} is not one block")

    with open(image, "r+b") as f:
        f.seek(pstart)
        block = f.read(BLOCK)
        margin = len(block) - len(block.lstrip(b"\0"))  # lz4_0padding: data is right-aligned
        llen = lend - lstart
        plain = ctypes.create_string_buffer(llen)
        if lz4.LZ4_decompress_safe(block[margin:], plain, BLOCK - margin, llen) != llen:
            die(f"{path}: pcluster at {pstart} does not decompress to {llen} bytes")
        data = bytearray(plain.raw)
        rel = offset - lstart
        if data[rel:rel + len(old)] != old:
            die(f"{path}+{offset:#x}: found {data[rel:rel + len(old)].hex()}, expected {old.hex()}")
        data[rel:rel + len(old)] = new

        packed = ctypes.create_string_buffer(2 * BLOCK)
        size = lz4.LZ4_compress_HC(bytes(data), packed, llen, 2 * BLOCK, 12)
        if not 0 < size <= BLOCK:
            die(f"{path}: patched pcluster compresses to {size} bytes, more than one block")
        check = ctypes.create_string_buffer(llen)
        if (lz4.LZ4_decompress_safe(packed.raw[:size], check, size, llen) != llen
                or check.raw != bytes(data)):
            die(f"{path}: patched pcluster does not decompress back")
        f.seek(pstart)
        f.write(bytes(BLOCK - size) + packed.raw[:size])
    print(f"  {path}+{offset:#x}: {old.hex()} -> {new.hex()} (pcluster {pstart}, {size} bytes)")
    return [(pstart, pstart + BLOCK)]


def replace_file(image, path, content):
    """Returns the changed byte ranges inside the old data."""
    nid = nid_of(image, path)
    with open(image, "r+b") as f:
        sb = read_sb(f)
        if sb_checksum(sb) != struct.unpack_from("<I", sb, 4)[0]:
            die("superblock checksum does not match the stock one")
        blocks, meta_blkaddr = struct.unpack_from("<II", sb, 36)
        f.seek(0, os.SEEK_END)
        if f.tell() != blocks * BLOCK:
            die(f"image size {f.tell()} is not the filesystem size {blocks * BLOCK}")

        ipos = meta_blkaddr * BLOCK + nid * 32
        f.seek(ipos)
        inode = bytearray(f.read(32))
        i_format = struct.unpack_from("<H", inode, 0)[0]
        if i_format & 1:
            die(f"{path}: extended inode, only compact ones are handled")
        if (i_format >> 1) & 7 not in (1, 3):
            die(f"{path}: not a compressed file")

        start = blocks
        f.seek(start * BLOCK)
        f.write(content + bytes(-len(content) % BLOCK))
        blocks += -(-len(content) // BLOCK)

        struct.pack_into("<H", inode, 0, i_format & ~(7 << 1))  # EROFS_INODE_FLAT_PLAIN
        struct.pack_into("<I", inode, 8, len(content))  # i_size
        struct.pack_into("<I", inode, 16, start)  # i_u.raw_blkaddr
        f.seek(ipos)
        f.write(inode)

        # The superblock checksum covers the rest of block 0, which holds the first inodes
        # when meta_blkaddr is 0: read it again after the inode write.
        sb = read_sb(f)
        struct.pack_into("<I", sb, 36, blocks)
        struct.pack_into("<I", sb, 4, sb_checksum(sb))
        f.seek(SB_OFFSET)
        f.write(sb)
    print(f"  {path}: {len(content)} bytes at block {start} (inode {nid})")
    return [(SB_OFFSET + 4, SB_OFFSET + 8), (SB_OFFSET + 36, SB_OFFSET + 40), (ipos, ipos + 32)]


def xattrs(f, nid):
    """h_name_filter and the (name index, name, value) xattrs of a compact inode."""
    meta_blkaddr, xattr_blkaddr = struct.unpack_from("<II", read_sb(f), 40)
    ipos = meta_blkaddr * BLOCK + nid * 32
    f.seek(ipos)
    icount = struct.unpack_from("<H", f.read(32), 2)[0]
    if not icount:
        return None, []
    name_filter, shared = struct.unpack("<IB7x", f.read(12))
    positions = [xattr_blkaddr * BLOCK + i * 4
                 for i in struct.unpack(f"<{shared}I", f.read(4 * shared))]
    pos, end = ipos + 32 + 12 + 4 * shared, ipos + 32 + 12 + 4 * (icount - 1)
    while pos < end:
        positions.append(pos)
        f.seek(pos)
        name_len, _, value_size = struct.unpack("<BBH", f.read(4))
        pos += (4 + name_len + value_size + 3) & ~3
    result = []
    for pos in positions:
        f.seek(pos)
        name_len, index, value_size = struct.unpack("<BBH", f.read(4))
        result.append((index, f.read(name_len), f.read(value_size)))
    return name_filter, result


def dir_data(f, nid):
    """The content of a directory stored flat (plain, or with its tail inline)."""
    meta_blkaddr = struct.unpack_from("<I", read_sb(f), 40)[0]
    ipos = meta_blkaddr * BLOCK + nid * 32
    f.seek(ipos)
    i_format, xattr_icount, i_mode, _, size, _, raw_blkaddr = struct.unpack_from("<HHHHIII",
                                                                                f.read(32))
    if i_format & 1 or i_mode & 0o170000 != 0o040000:
        die(f"inode {nid}: not a compact directory inode")
    layout = (i_format >> 1) & 7
    if layout == 0:  # EROFS_INODE_FLAT_PLAIN
        tail = 0
    elif layout == 2:  # EROFS_INODE_FLAT_INLINE
        tail = size % BLOCK
    else:
        die(f"inode {nid}: unexpected directory layout {layout}")
    data = b""
    if size > tail:
        f.seek(raw_blkaddr * BLOCK)
        data = f.read(size - tail)
    if tail:
        f.seek(ipos + 32 + (12 + 4 * (xattr_icount - 1) if xattr_icount else 0))
        data += f.read(tail)
    return data


def dir_entries(data):
    """(name, nid, file type) of each erofs_dirent in directory content."""
    entries = []
    for start in range(0, len(data), BLOCK):
        blk = data[start:start + BLOCK]
        dirents = [struct.unpack_from("<QHBx", blk, i)
                   for i in range(0, struct.unpack_from("<H", blk, 8)[0], 12)]
        for i, (nid, nameoff, file_type) in enumerate(dirents):
            end = dirents[i + 1][1] if i + 1 < len(dirents) else len(blk)
            entries.append((blk[nameoff:end].rstrip(b"\0"), nid, file_type))
    return entries


def dir_content(entries):
    """Directory content as mkfs.erofs writes it: entries sorted by name, a new block when
    the next one does not fit, each block its erofs_dirent array and then the names."""
    data, blk = b"", []

    def block(last):
        dirents, names = b"", b""
        for name, nid, file_type in blk:
            dirents += struct.pack("<QHBx", nid, 12 * len(blk) + len(names), file_type)
            names += name
        return dirents + names + (b"" if last else bytes(BLOCK - len(dirents) - len(names)))

    for entry in sorted(entries):
        if sum(12 + len(e[0]) for e in blk) + 12 + len(entry[0]) > BLOCK:
            data += block(False)
            blk = []
        blk.append(entry)
    return data + block(True)


def add_file(image, path, content, mode, uid, gid, label):
    """Returns the changed byte ranges inside the old data."""
    parent, name = os.path.split(path)
    pnid = nid_of(image, parent)
    with open(image, "r+b") as f:
        sb = read_sb(f)
        if sb_checksum(sb) != struct.unpack_from("<I", sb, 4)[0]:
            die("superblock checksum does not match")
        inos = struct.unpack_from("<Q", sb, 16)[0]
        blocks, meta_blkaddr = struct.unpack_from("<II", sb, 36)
        f.seek(0, os.SEEK_END)
        if f.tell() != blocks * BLOCK:
            die(f"image size {f.tell()} is not the filesystem size {blocks * BLOCK}")

        # Reading the directory and writing it again must give back the same bytes.
        old = dir_data(f, pnid)
        entries = dir_entries(old)
        if dir_content(entries) != old:
            die(f"{parent}: the directory does not come out the same when written again")
        if name.encode() in (e[0] for e in entries):
            die(f"{path}: already in the image")
        # Every stock inode has security.selinux only, so the parent's name filter is ours.
        name_filter, parent_xattrs = xattrs(f, pnid)
        if [x[:2] for x in parent_xattrs] != [(6, b"selinux")]:  # EROFS_XATTR_INDEX_SECURITY
            die(f"{parent}: xattrs other than security.selinux")

        # The inode and its xattrs take a block of their own, the data follows.
        nid = (blocks - meta_blkaddr) * BLOCK // 32
        entry = struct.pack("<BBH", 7, 6, len(label)) + b"selinux" + label.encode()
        xattr = struct.pack("<IB7x", name_filter, 0) + entry + bytes(-len(entry) % 4)
        inode = struct.pack("<HHHHIIIIHHI", 0,  # compact, EROFS_INODE_FLAT_PLAIN
                            1 + (len(xattr) - 12) // 4, 0o100000 | mode, 1, len(content), 0,
                            blocks + 1, inos + 1, uid, gid, 0)
        f.seek(blocks * BLOCK)
        f.write(inode + xattr + bytes(BLOCK - len(inode) - len(xattr)))
        f.write(content + bytes(-len(content) % BLOCK))
        blocks += 1 + -(-len(content) // BLOCK)

        new = dir_content(entries + [(name.encode(), nid, 1)])  # EROFS_FT_REG_FILE
        start = blocks
        f.write(new + bytes(-len(new) % BLOCK))
        blocks += -(-len(new) // BLOCK)
        ipos = meta_blkaddr * BLOCK + pnid * 32
        f.seek(ipos)
        pinode = bytearray(f.read(32))
        struct.pack_into("<H", pinode, 0, struct.unpack_from("<H", pinode, 0)[0] & ~(7 << 1))
        struct.pack_into("<I", pinode, 8, len(new))  # i_size
        struct.pack_into("<I", pinode, 16, start)  # i_u.raw_blkaddr
        f.seek(ipos)
        f.write(pinode)

        sb = read_sb(f)
        struct.pack_into("<Q", sb, 16, inos + 1)
        struct.pack_into("<I", sb, 36, blocks)
        struct.pack_into("<I", sb, 4, sb_checksum(sb))
        f.seek(SB_OFFSET)
        f.write(sb)
    print(f"  {path}: {len(content)} bytes, new inode {nid}, {parent} at block {start}")
    return [(SB_OFFSET + 4, SB_OFFSET + 8), (SB_OFFSET + 16, SB_OFFSET + 24),
            (SB_OFFSET + 36, SB_OFFSET + 40), (ipos, ipos + 32)]


def check_added(image, path, mode, uid, gid, label):
    nid = nid_of(image, path)
    with open(image, "rb") as f:
        meta_blkaddr = struct.unpack_from("<I", read_sb(f), 40)[0]
        f.seek(meta_blkaddr * BLOCK + nid * 32)
        i_mode, i_uid, i_gid = struct.unpack_from("<4xH18xHH", f.read(32))
        found = (i_mode, i_uid, i_gid, xattrs(f, nid)[1])
    if found != (0o100000 | mode, uid, gid, [(6, b"selinux", label.encode())]):
        die(f"{path}: mode, owner or label in the patched image is not the expected one")


def check_diff(a, b, size, ranges):
    """Fail unless the first size bytes of a and b differ only inside ranges."""
    with open(a, "rb") as fa, open(b, "rb") as fb:
        for pos in range(0, size, BLOCK):
            x, y = fa.read(BLOCK), fb.read(BLOCK)
            if x == y:
                continue
            for i in range(len(x)):
                if x[i] != y[i] and not any(s <= pos + i < e for s, e in ranges):
                    die(f"unexpected change at byte {pos + i}")


def main():
    if os.path.isdir(HOST_BIN):
        os.environ["PATH"] = HOST_BIN + os.pathsep + os.environ["PATH"]
    for tool in ("dump.erofs", "fsck.erofs", "fec"):
        if not shutil.which(tool):
            die(f"{tool} not found")
    stock_sums = read_sums("images.sha256")
    patched_sums = read_sums("images-patched.sha256")

    for name, (out_name, patches) in PATCHES.items():
        stock = os.path.join(IMAGES_DIR, name)
        out = os.path.join(IMAGES_DIR, out_name)
        tmp = out + ".tmp"
        print(f"{name} -> {out_name}")
        if sha256(stock) != stock_sums.get(name):
            die(f"{stock} does not match images.sha256 (run extract-images.sh)")
        sb = run("dump.erofs", "-s", stock)
        if (not re.search(r"blocksize:\s+4096$", sb, re.M)
                or not re.search(r"incompatible features:\s+lz4_0padding\s*$", sb, re.M)):
            die(f"{stock}: not a plain 4k lz4_0padding EROFS image")

        # The footer rebuilt from the unchanged data must give back the stock image.
        stock_size, args = footer_info(stock)
        shutil.copyfile(stock, tmp)
        run("python3", AVBTOOL, "erase_footer", "--image", tmp)
        data_size = os.path.getsize(tmp)
        run("python3", AVBTOOL, "add_hashtree_footer", "--image", tmp,
            "--partition_size", str(stock_size), *args)
        if not filecmp.cmp(stock, tmp, shallow=False):
            os.remove(tmp)
            die(f"{stock}: the rebuilt AVB footer differs from the stock one")
        run("python3", AVBTOOL, "erase_footer", "--image", tmp)

        expected, ranges, added = {}, [], []
        for patch in patches:
            if patch[0] == "bytes":
                _, path, offset, old, new = patch
                old, new = bytes.fromhex(old), bytes.fromhex(new)
                if path not in expected:
                    expected[path] = bytearray(cat(stock, path))
                ranges += patch_bytes(tmp, path, offset, old, new)
                expected[path][offset:offset + len(new)] = new
            elif patch[0] == "append":
                _, path, text, digest = patch
                if path in expected:
                    die(f"{path}: append after another patch of the same file")
                content = cat(stock, path) + text.encode()
                if hashlib.sha256(content).hexdigest() != digest:
                    die(f"{path}: sha256 of the stock content + text does not match")
                ranges += replace_file(tmp, path, content)
                expected[path] = content
            elif patch[0] == "file":
                _, path, src, digest = patch
                content = open(os.path.join(ANDROID_ROOT, src), "rb").read()
                if hashlib.sha256(content).hexdigest() != digest:
                    die(f"{src}: sha256 does not match")
                ranges += replace_file(tmp, path, content)
                expected[path] = content
            elif patch[0] == "add":
                _, path, src, digest, mode, uid, gid, label = patch
                content = open(os.path.join(ANDROID_ROOT, src), "rb").read()
                if hashlib.sha256(content).hexdigest() != digest:
                    die(f"{src}: sha256 does not match")
                ranges += add_file(tmp, path, content, mode, uid, gid, label)
                expected[path] = content
                added.append((path, mode, uid, gid, label))
            else:
                die(f"{patch[1]}: unknown patch kind {patch[0]}")

        for path, content in expected.items():
            if cat(tmp, path) != bytes(content):
                die(f"{path}: content in the patched image is not the expected one")
        for path, mode, uid, gid, label in added:
            check_added(tmp, path, mode, uid, gid, label)
        check_diff(stock, tmp, data_size, ranges)
        if subprocess.run(["fsck.erofs", "--extract", tmp], capture_output=True).returncode:
            die(f"{out_name}: fsck.erofs failed")

        size = partition_size(os.path.getsize(tmp), stock_size, args)
        run("python3", AVBTOOL, "add_hashtree_footer", "--image", tmp,
            "--partition_size", str(size), *args)
        digest = sha256(tmp)
        if out_name in patched_sums and patched_sums[out_name] != digest:
            os.remove(tmp)
            die(f"{out_name}: sha256 {digest} does not match images-patched.sha256")
        os.replace(tmp, out)
        print(f"  {digest}  {out_name}" + ("" if size == stock_size else
                                           f" (partition {stock_size} -> {size} bytes)")
              + ("" if out_name in patched_sums else "  (not in images-patched.sha256 yet)"))


if __name__ == "__main__":
    main()
