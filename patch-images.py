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
        # 199 external modules of the GKI 6.12.122 kernel (emerald-kernel branch
        # gki-6.12.122, vermagic 6.12.122-4k-ge7bfa0cef142), replacing the stock 6.12.30
        # ones in place: the 175 modules of waves B01-B17 plus 24 new GPU/met/scheduler
        # ones (gpu_stack/sched_stack/g2_stack). Sources, builds and ABI checks:
        # device/xiaomi/emerald-kernel/README.md. The closed stock modules (binder_gki,
        # millet_*, metis, mi_schedule, mtk-swpm-dbg-v6789) stay in the image unchanged
        # but are not in modules.load.
        ("file", "/lib/modules/adsp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/adsp.ko",
         "eaf1e1bb5d60f47573b12dbd9e457843a95ec2c83a42873a9a004fc588249700"),
        ("file", "/lib/modules/archcounter_timesync.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/archcounter_timesync.ko",
         "15769bf95295f66c4cc968d996fc3c62cf21417c494504c47c5e01d78c3d78e7"),
        ("file", "/lib/modules/arm_dsu_pmu.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/arm_dsu_pmu.ko",
         "df888430ef244c1f0a316c90a9ece4093bf86c3a34aa1577e59a0bfd5c468a4a"),
        ("file", "/lib/modules/atf_logger.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/atf_logger.ko",
         "85f32655e5bec8df4d37832cd50611dd1b89d6fd7c8537bdabe9aa4b6ca1a136"),
        ("file", "/lib/modules/audio_ipi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/audio_ipi.ko",
         "cdbfd2324f18541e37511d04882307e897818fb2e6d3fc1ab70cf1a38beb7831"),
        ("file", "/lib/modules/backlight_cooling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/backlight_cooling.ko",
         "b0ba242908bd9a19b38afcba8271e4a008cb9c17708b7cf9010add39cf244596"),
        ("file", "/lib/modules/binder_prio.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/binder_prio.ko",
         "e8c915bcd1eb52ef3dca19ae27ea66aeed2538ba5617eb41c74bf84db8425db7"),
        ("file", "/lib/modules/board_temp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/board_temp.ko",
         "a86a4b9c62c66f7adaba2487d3c5707bc7f258fdaa3ee1ba26521ce286eb89ee"),
        ("file", "/lib/modules/bt_drv_connac1x.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/bt_drv_connac1x.ko",
         "34ebe65f99d834d051616e874d9e83510a32351022611601b65faac28743e7b6"),
        ("file", "/lib/modules/btif_drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/btif_drv.ko",
         "16f4c413bde0d6d2f4aedb1fa383282f4a342af7043080f78712cd893daa20aa"),
        ("file", "/lib/modules/c2k_usb.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb.ko",
         "3f141ff2a728120289933792781ed85d202c5dca13e07a90a9535e170c5db86d"),
        ("file", "/lib/modules/c2k_usb_f_via_atc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_atc.ko",
         "56f7cc800fb325791181fb931dc62d9fcfce18392f38e3b86f6854ec597cccdc"),
        ("file", "/lib/modules/c2k_usb_f_via_ets.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_ets.ko",
         "5b9ac238ffbaf6b686da41dc87f5073a35d59fe46d91a87a6e61e4a189abd0e5"),
        ("file", "/lib/modules/c2k_usb_f_via_modem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/c2k_usb_f_via_modem.ko",
         "9772dcf132f3441d13db81e2a9e721162564d88818acc78dd0abc1afac5d6e93"),
        ("file", "/lib/modules/cam_qos.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cam_qos.ko",
         "b38fa02981afc2ff45d11b578f5cce8f2de239c654671e177b51d182e1aadf53"),
        ("file", "/lib/modules/camera_dip_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_dip_isp6s.ko",
         "89d609d3ec55c46f2ed477a1629f0296037911a46088a8e1aa7b6d87d3d69b55"),
        ("file", "/lib/modules/camera_eeprom.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_eeprom.ko",
         "a9b2f76e5a18df190bdfbc490d3ad4ca2cd3a287c0eb3b59b051502db88cdf33"),
        ("file", "/lib/modules/camera_fdvt_isp51.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_fdvt_isp51.ko",
         "22d708a72de34fd8edfb7fd8987871e1288619f32db31898f58f4e1935898de0"),
        ("file", "/lib/modules/camera_isp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_isp.ko",
         "34ef4cc0f3d6d944926e1da232846dcec8de53a7584c573287ace9dff4971191"),
        ("file", "/lib/modules/camera_mem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_mem.ko",
         "175995cb546c9e6e436b6125c57ee3e5085e8ffd005e0450d69bab68ef4828f1"),
        ("file", "/lib/modules/camera_rsc_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/camera_rsc_isp6s.ko",
         "d83285695e0e2ecafeb699b397ba2cdbe93688d5aef7295654b93c0ad46480fc"),
        ("file", "/lib/modules/ccci_auxadc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_auxadc.ko",
         "c38872b5d854706477931028973df8f599d81ca3276f924ba7ead55acfab1a27"),
        ("file", "/lib/modules/ccci_ccif.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_ccif.ko",
         "d7b58e2fd3b65f4e3c12ba35b50ef8f3d6a390838b814558a24cae9e25ee3287"),
        ("file", "/lib/modules/ccci_dpmaif.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_dpmaif.ko",
         "b3d6ca56468853fdef0b4a82c4ef37b948e34faf895dc8f800bc5cb3b0eab76b"),
        ("file", "/lib/modules/ccci_fsm_scp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_fsm_scp.ko",
         "ce7448e18b93890c1ffaa4cfb0d9868556cd9032f5f2b7152b97d81cd80ea69b"),
        ("file", "/lib/modules/ccci_md_all.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_md_all.ko",
         "dc639db751ee973254d1a9d3d86957994b9e5ba8b6b9f2a0bb89880375aaae05"),
        ("file", "/lib/modules/ccci_util_lib.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccci_util_lib.ko",
         "d81ead17a439d53fb2629ef5b8a1adb98394554af02b6660336458dbdf453d39"),
        ("file", "/lib/modules/ccidvfs.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccidvfs.ko",
         "c813cc661d29f1a23b5817c6bf1c8d0c06a808689ddffc8e361f8a9206ede28c"),
        ("file", "/lib/modules/ccmni.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ccmni.ko",
         "af17049c15afb05e919065daae039eba0c4a8ce48317de6726ba7c315d375cae"),
        ("file", "/lib/modules/cfg80211.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cfg80211.ko",
         "cb49ccb047677c46a83f3bce53b7c1419ea600f236b236b4e290185a178c8b24"),
        ("file", "/lib/modules/clk-disable-unused.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/clk-disable-unused.ko",
         "51b03c0c59143b8dafdb0c2e6f37fc882b215791f7c66307d2c713007f976ae2"),
        ("file", "/lib/modules/cmdq-sec-drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cmdq-sec-drv.ko",
         "33fb187783fbcc6432d5a89f75463dd80598c0d3b512c809a04cbccbed01143c"),
        ("file", "/lib/modules/connadp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/connadp.ko",
         "0e703b736d7c5317fd41bea0b5c9b7e61b3c5521a4a005b2af584ae51f3b5256"),
        ("file", "/lib/modules/connfem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/connfem.ko",
         "ee13af28fe0c2096c1736374eecc07292866980d6741c01dee33f67fca8d3afa"),
        ("file", "/lib/modules/cpudvfs.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cpudvfs.ko",
         "b3c04e98658cd8469a972733081ed4fb860882cbc970ae17da759dbb34eede3e"),
        ("file", "/lib/modules/cpufreq_sugov_ext.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cpufreq_sugov_ext.ko",
         "6e45e7f98b730f2d932c5b7aefac1839bff093e4d0eaed680ed1a0a81fc7886a"),
        ("file", "/lib/modules/cpuqos_v3.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/cpuqos_v3.ko",
         "d5a3331d93e280ceeb3517b1f510e111ba8b0ed277102b6864a94ca0c37f1e75"),
        ("file", "/lib/modules/devmpu.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/devmpu.ko",
         "502cee10eddcb712efccf0ec86169fea888647e0d23b0fd09d37e6e7e4241109"),
        ("file", "/lib/modules/elliptic-ultrasound.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/elliptic-ultrasound.ko",
         "5cad8ca2e2bb95a97cf0640ed51f8dd5de1c626e001c256c93fa91bf240064f3"),
        ("file", "/lib/modules/fhctl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/fhctl.ko",
         "3aae7bff13b4615fbc5d291b4050e98b5ec775b1273e11e0cd3b541c30f181f4"),
        ("file", "/lib/modules/flashlight.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/flashlight.ko",
         "3799cc2bb366659a0500be515d6d2258c9eef0cf9a915c59e7f252878801bf78"),
        ("file", "/lib/modules/flashlights-mt6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/flashlights-mt6789.ko",
         "4cf4320ba4d91bdd6c3ae0eccca065212b609ffcd6e73b46ae7214f86734a87a"),
        ("file", "/lib/modules/fmradio_drv_mt6631_6635.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/fmradio_drv_mt6631_6635.ko",
         "1d752161321401d6317eea026bdfde38ee3aa5f75469d5542b960cee118a5ff2"),
        ("file", "/lib/modules/fpsgo.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/fpsgo.ko",
         "5ba8c478de8a427f2ee0f09a65a153a491fd7fc30a2402bbd8925fe14b5e7ccf"),
        ("file", "/lib/modules/ft3683g.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ft3683g.ko",
         "a4cf3844997a5d9754d12d2e82e81f81905f0025926ca5798b79b9c5b73aea60"),
        ("file", "/lib/modules/ged.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ged.ko",
         "ed9cb1a0c195e52e649ac958ed1ef7f64079012ced690378e98c8b070b41fedc"),
        ("file", "/lib/modules/gps_drv_stp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gps_drv_stp.ko",
         "cd0275a958a548ea8eb69438c183bd4108742f04b237aed78c8f642cf1573de8"),
        ("file", "/lib/modules/gps_pwr.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gps_pwr.ko",
         "0b9add348dd1cfd6e41425f6b22acf4eab05d237cde134b9d6d0717cccbabe5a"),
        ("file", "/lib/modules/gt9916.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gt9916.ko",
         "a4759c6ed0889f92e2e0b8cb784ce738cd890929e3b3eab62ca56bf6b8a1f990"),
        ("file", "/lib/modules/gz_ipc_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_ipc_mod.ko",
         "edfa61e75fde7919966c0aca751e942dc89870a57c687ac6d45e108bb2c8db59"),
        ("file", "/lib/modules/gz_irq_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_irq_mod.ko",
         "1eb7d9709793b6feb5c14ad537c9fd2d263d55d8cd33db35c86256b75c1ce328"),
        ("file", "/lib/modules/gz_log_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_log_mod.ko",
         "5330224784ac7fb5042a2f16de9b8bed4808a57d220509978ba5017f6cc3a7ff"),
        ("file", "/lib/modules/gz_main_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_main_mod.ko",
         "3711e75bb08777036c2327355069a8ce66b59d3a4fd8aa9832e4c9ad368c1381"),
        ("file", "/lib/modules/gz_trusty_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_trusty_mod.ko",
         "ffd8f10a5621d05ff2b1806d595fd0ab6a5caa3c3c5e5003e7454775a2ce0288"),
        ("file", "/lib/modules/gz_tz_system.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_tz_system.ko",
         "ad17aefe231004c3c3c38c6be1fd778a835bbd6acda46139f0ee12f544e26489"),
        ("file", "/lib/modules/gz_virtio_mod.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/gz_virtio_mod.ko",
         "b249c921a17278eeef49074fe3d829870f3c9be3ab4121622c91d3546bb668d1"),
        ("file", "/lib/modules/hf_manager.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/hf_manager.ko",
         "823bf7105fd6cdf59a58a066ee034762444db9ad21ba188fc525a89ffbd10494"),
        ("file", "/lib/modules/imgsensor_isp6s.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/imgsensor_isp6s.ko",
         "16b5e8deb7e049367aeabaed1e20eb32b769410b141b8913453c07d7a4f85065"),
        ("file", "/lib/modules/iommu_gz.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/iommu_gz.ko",
         "51aeb378ed2319cbd0cb4a2cb9ce112ecdb0cd5fb73495d709b0a9489298a711"),
        ("file", "/lib/modules/iommu_test.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/iommu_test.ko",
         "dbee4a873cefa242ec124380da899687eb89b6450a46644e090cf74cb131e918"),
        ("file", "/lib/modules/iorap2.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/iorap2.ko",
         "9e8a61d3e578e60b9ba6219e546309af8c1eb4709170826c84053f91ea5302fa"),
        ("file", "/lib/modules/libarc4.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/libarc4.ko",
         "6c76d20279ade4e2574d034eb69f13072b3278ab64f7ecd1d2c89b286df08323"),
        ("file", "/lib/modules/lm3643.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/lm3643.ko",
         "4bdfc2ca844c9578a61a818d1a7e91c6722d655d7ede214e99f325bb69a1e968"),
        ("file", "/lib/modules/load_track.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/load_track.ko",
         "f0c73f38b1a4947c5b151d8ef77413c866d874cbd04c0a62edf00c6ab0618809"),
        ("file", "/lib/modules/mac80211.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mac80211.ko",
         "7b60c9f853d7f2360f7564f689008d9e7e0105425711881455ddd6003e844a97"),
        ("file", "/lib/modules/main2af.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/main2af.ko",
         "0cf345967e47ccc56a3580eaba9148431a8b4cd7f636dea13deff8afbd3128c7"),
        ("file", "/lib/modules/main3af.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/main3af.ko",
         "640555d5df9375f07da8de8d9b7fd4869bf606f93f7d34a0bb7ce32c3c87352a"),
        ("file", "/lib/modules/mainaf.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mainaf.ko",
         "8bb913fe89795f18924eaa31e32bc8e175577bdded478a8f0cfe42deb7eaa6b2"),
        ("file", "/lib/modules/mali_kbase_mt6789_a16w_jm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mali_kbase_mt6789_a16w_jm.ko",
         "25d32665fb7863a6742918b678c8b331770deeb202ca57b59c20352249e71c13"),
        ("file", "/lib/modules/mali_mgm_mt6789_a16w_jm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mali_mgm_mt6789_a16w_jm.ko",
         "970f97ccd148e5637b1b02d68627d5efbee763f39135d39bce545f25d9ca4707"),
        ("file", "/lib/modules/mali_prot_alloc_mt6789_a16w_jm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mali_prot_alloc_mt6789_a16w_jm.ko",
         "556406e292f443503e3bb67a0fe81cf2823c034a1a452fd274d63d6a25620b30"),
        ("file", "/lib/modules/mcupm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mcupm.ko",
         "c2c1e4d9855bbc4cb861d156705e4f6ce4eb4a23fb77d6ea13e64ab4101ae89e"),
        ("file", "/lib/modules/md_cooling_all.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/md_cooling_all.ko",
         "a908e571c4fd3b317f02349cf090fd76f42954b4e9be3d493065970714a9b75c"),
        ("file", "/lib/modules/mddp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mddp.ko",
         "6aaf6d53b80f38ec3beb84e8f8695a94d9f51eada511b691015f38d21efe1a6f"),
        ("file", "/lib/modules/mdp_drv_mt6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mdp_drv_mt6789.ko",
         "d54ffcc5645014f58342375260e52fdbc0d1e3552eaaedc736415ab3dfb09f81"),
        ("file", "/lib/modules/met.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met.ko",
         "1ac7ff753218482ed2770fef5355c026b3dd77058915d755c39617a07a12e27a"),
        ("file", "/lib/modules/met_backlight_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_backlight_api.ko",
         "28bcdcba134264ad44a5186cd22ac66d698801175b8bcae11963874f13476ed6"),
        ("file", "/lib/modules/met_emi_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_emi_api.ko",
         "f9ae869f0e1ea62cbae0ef56c8149bd967cbf592c8660acd5ab8c57cd7ee01ab"),
        ("file", "/lib/modules/met_gpu_adv_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_gpu_adv_api.ko",
         "eed913bc329d9303bc28ec2553dcd96bc76c6f5a9b106dff7940bca36f0a3e20"),
        ("file", "/lib/modules/met_gpu_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_gpu_api.ko",
         "570437bae8079c7942476df54aa9e12c6170dc648e2387cf3aa2e71d1e9a628c"),
        ("file", "/lib/modules/met_ipi_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_ipi_api.ko",
         "b337890cb0bf390dd31edba73a6cc8a0b4bb78de7476f0eaae70f0073aa6aa13"),
        ("file", "/lib/modules/met_mcupm_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_mcupm_api.ko",
         "ae3c5960ab04b7633b5eb7b47e662f16418bdd844baee188feb7158a7734efc0"),
        ("file", "/lib/modules/met_scmi_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_scmi_api.ko",
         "d37686aeba419f91b1997c5ea9d72af0ce52bf5b47f3d380d78ab70252df065b"),
        ("file", "/lib/modules/met_sspm_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_sspm_api.ko",
         "ec85663563cb47df4b1e30faf2a8a9d9a0acfdf9556af51306144b4747f78863"),
        ("file", "/lib/modules/met_vcore_api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/met_vcore_api.ko",
         "0b32a363e09c7cd6e5031dc0b9bd3a9b5c1f2d3c8d7cf978a5f34a02abbd8cbf"),
        ("file", "/lib/modules/mi_rmap_efficiency.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mi_rmap_efficiency.ko",
         "037363bc0868e9e36fe884798897755b958c8e27be9902081355d00af57694b9"),
        ("file", "/lib/modules/mi_thermal_message.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mi_thermal_message.ko",
         "e1587ceeed782a7fa38bcee9b2789bdb4730d93b2a220e9740a1099b126e728f"),
        ("file", "/lib/modules/mi_wmark.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mi_wmark.ko",
         "eb65e57ea219063f7532cbeec30ebce0e980c3c8a409450ae78e66d2b588fa2e"),
        ("file", "/lib/modules/mt6358-accdet.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mt6358-accdet.ko",
         "7e37eb8b64f5e5e0916a51fe602a73e1b92956734f84160eac374b72e9b0b0f6"),
        ("file", "/lib/modules/mt6789-mt6366.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mt6789-mt6366.ko",
         "4017d1355a744b28b26866c72a8dc128770623c2965d4e0bce728ab5fb345046"),
        ("file", "/lib/modules/mtk-btcvsd.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-btcvsd.ko",
         "c8fd032a88a7487b56d88d16c237f100965ecce2773e834272240bd61ecb6a3c"),
        ("file", "/lib/modules/mtk-composite.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-composite.ko",
         "58b0dcc4e69cc3935db66aa5de3125bd14f969703fa46b0178a77ca6c5e5ac8e"),
        ("file", "/lib/modules/mtk-cqdma.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-cqdma.ko",
         "5190f5e3f825d65d18ab8a788dd58826fb4184c80595fb91cdf19a8e92bc96db"),
        ("file", "/lib/modules/mtk-dvfsrc-start.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-dvfsrc-start.ko",
         "5a6c9c5b3ebf13bbbf153721816054dd965ab7a8365f35b687f833c7c2b378eb"),
        ("file", "/lib/modules/mtk-lpm-dbg-common-v1-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-lpm-dbg-common-v1-legacy.ko",
         "18dd0f97e4dd1a59a9d4f0ce4b240cb34a629c2a24a378c4db3ee19f4a5959bb"),
        ("file", "/lib/modules/mtk-lpm-dbg-mt6789-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-lpm-dbg-mt6789-legacy.ko",
         "d3479a039f935dba4899c0935b1218c641e29471d5c7d5c4629cc7b89fd2701d"),
        ("file", "/lib/modules/mtk-lpm-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-lpm-legacy.ko",
         "a7503ec6ab1b970f75a6771dcf74a8c5c75142692bd8e00db4d7f64b481e8928"),
        ("file", "/lib/modules/mtk-lpm-plat-v1-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-lpm-plat-v1-legacy.ko",
         "08f0d784975923f2eeeb5ca868da6df60905d7f9a0adc6c551e9961914de2429"),
        ("file", "/lib/modules/mtk-mbox.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-mbox.ko",
         "9da506f76fffb3b4b772fded63df758114df9e5cd5afb479078b0af108469f65"),
        ("file", "/lib/modules/mtk-pm-domain-disable-unused.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-pm-domain-disable-unused.ko",
         "881ad8a6e14fe8a929fdf3b0008fecc61b95781f337046a8de7bf80950944a8d"),
        ("file", "/lib/modules/mtk-pwm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-pwm.ko",
         "82cee51db9863098f2ad9a904c9b677c855b92316289aeb71e808bd4d37321c6"),
        ("file", "/lib/modules/mtk-scp-audiocommon.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-audiocommon.ko",
         "b0e395bb7ffa2262fefbf5f55cabf20300a06e9b0179a0d6e7f2e9d47444f78d"),
        ("file", "/lib/modules/mtk-scp-ultra.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-ultra.ko",
         "44372f224f728de4a28ac32aa132bd86383f6ca570330cc3dfe622738bb0d9e9"),
        ("file", "/lib/modules/mtk-scp-vow.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-scp-vow.ko",
         "68c13c83c1f0d6f3a4dcb8c4bcea61bae9f380591ccebb7d52fba5da08e47031"),
        ("file", "/lib/modules/mtk-sp-spk-amp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-sp-spk-amp.ko",
         "8bbc0512bd783681e0b4118045b5005ad5f80915b9af9cd939f03dd05bd815fe"),
        ("file", "/lib/modules/mtk-ssc-dbg-v2.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-ssc-dbg-v2.ko",
         "335450bf85c6e3994fbe58dada3d208b202410b1fa801586c2709170a122152f"),
        ("file", "/lib/modules/mtk-ssc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-ssc.ko",
         "5aec5f6aefff2dbfc62b882e5aff962d548a3e1c6c620db6057803e8f7b26408"),
        ("file", "/lib/modules/mtk-swpm-dbg-common-v1-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-swpm-dbg-common-v1-legacy.ko",
         "3ada00b45800e234db8003caffa0ace8cd7c6ac1acfefc4900d5c8a1cd95e30d"),
        ("file", "/lib/modules/mtk-swpm-legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-swpm-legacy.ko",
         "62aaca716d78c8f780e00433aba2d4d7916d89e550cfd2415dd53af0633e990c"),
        ("file", "/lib/modules/mtk-vcodec-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vcodec-common.ko",
         "55a096693af71cfe9b7d97d20ab6a282b8eacc7168a893d9ae4e9405c04d3f06"),
        ("file", "/lib/modules/mtk-vcodec-dec.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vcodec-dec.ko",
         "c371c4dc7394909af7a62a932e0c5eba4a40e3978f6ef9efe46975b5a68ec7ad"),
        ("file", "/lib/modules/mtk-vcodec-enc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vcodec-enc.ko",
         "24931ad0998bde1f746e9e588dadf775ccbb8617bb9ef50822f9c81cb30641f6"),
        ("file", "/lib/modules/mtk-vcodec-sys-api.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vcodec-sys-api.ko",
         "fe084edae3bd01d1e6a6281e9cd67e89771a70a43ff252ab8833d22e3101d571"),
        ("file", "/lib/modules/mtk-vcu.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vcu.ko",
         "2c51e3100656113c70c04c73ac9e71c7e3493bf08408b6235a7bf8b802ea24cc"),
        ("file", "/lib/modules/mtk-vow.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk-vow.ko",
         "def743ce0cfcbcc4ee12e8a47b7bc3883c331f29263cbf6704703fb28b0d6610"),
        ("file", "/lib/modules/mtk_apu_power_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_apu_power_throttling.ko",
         "c2d11080fd4e5f628ef946635ae874c51f6c14614b83bdaaf0a7dc9c9ee9740e"),
        ("file", "/lib/modules/mtk_battery_oc_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_battery_oc_throttling.ko",
         "e9f7ee55e53e6df74d77c7a8a0a11f2e60735929307ba0cd81f15c5c66533c35"),
        ("file", "/lib/modules/mtk_bp_thl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_bp_thl.ko",
         "4e015c05a66f5f234b8dbd4040935acd8189a55cac8d915fbca57020bd668525"),
        ("file", "/lib/modules/mtk_cm_ipi_legacy_v1.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_cm_ipi_legacy_v1.ko",
         "dd42b4b63867f9d542adee198ee6e5e207701a90b248c236d77cc05b5220268a"),
        ("file", "/lib/modules/mtk_cm_mgr_legacy_v1.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_cm_mgr_legacy_v1.ko",
         "3f2f91e13c9d06e88882f4928467ffafcfaf0e5db2d993e0b52a33bae5e8e949"),
        ("file", "/lib/modules/mtk_cm_mgr_mt6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_cm_mgr_mt6789.ko",
         "3f3e521b40265cca6b80b84a781e6f34924dbf5853a09e58000e287e2bd5312d"),
        ("file", "/lib/modules/mtk_core_ctl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_core_ctl.ko",
         "f54d7db00c857f7243948855c490c42f1392d950db557531a249fdb6056d470c"),
        ("file", "/lib/modules/mtk_cpu_power_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_cpu_power_throttling.ko",
         "610c0455773162eb936faa5fdbc32b3aef670251bdaa1a1eead093f2e1cb8b48"),
        ("file", "/lib/modules/mtk_disp_sec.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_disp_sec.ko",
         "b6a8e7da6c74def1c9c5d9f2fd2cd17636b27383d3e429a5e4281548e6b4b1c4"),
        ("file", "/lib/modules/mtk_dynamic_loading_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_dynamic_loading_throttling.ko",
         "79bfba5a85e42b6c10dbdef3bcfbe43d852a8fcab58f47f49b36ecb1f655f283"),
        ("file", "/lib/modules/mtk_fpsgo_v3.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_fpsgo_v3.ko",
         "56dda1c181221df5b1e2b06fe5009e31cde51234ecc243228869a2471216e69e"),
        ("file", "/lib/modules/mtk_gpu_hal.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_gpu_hal.ko",
         "6a43a443cd5221b74e081477d1df678ad2b1bcffdee6ea88f1bbfcc5d9c18319"),
        ("file", "/lib/modules/mtk_gpu_power_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_gpu_power_throttling.ko",
         "3598fe35497c8869a354ca7a73648988b4a3913d03a1cdd759ce177f313bdabb"),
        ("file", "/lib/modules/mtk_gpu_qos.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_gpu_qos.ko",
         "b858eb0bc59cf518fbf04b2bb3fabc3f087f015afeb38c0d19be25ab860a0031"),
        ("file", "/lib/modules/mtk_gpufreq_mt6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_gpufreq_mt6789.ko",
         "8a9388ba46802b2f70bd589415ebbf3ac87826803f671d23fcf31f4eb0926ba2"),
        ("file", "/lib/modules/mtk_gpufreq_wrapper_legacy.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_gpufreq_wrapper_legacy.ko",
         "637ae3c52307dc0c5e34e97efaf93f19ebd22ad9ea5b0e4d2c4502b5176c2c10"),
        ("file", "/lib/modules/mtk_heap_debug.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_heap_debug.ko",
         "af5100e246693049d39dcfc00b95a372becb1d0bcb10e093a976a7767fa45114"),
        ("file", "/lib/modules/mtk_ioctl_powerhal.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_ioctl_powerhal.ko",
         "2ca23016a28f02bd1f03614911c4767594516cad8c82e9253efbb5c02a79e75d"),
        ("file", "/lib/modules/mtk_ioctl_touch_boost.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_ioctl_touch_boost.ko",
         "ba8271787931e61aa99e357ea5f5dd30043abb37d59ffe6dbfeac4fb96485af6"),
        ("file", "/lib/modules/mtk_irtx_pwm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_irtx_pwm.ko",
         "ef3d0465fa7df4547d4523c22bd3ad913ba3429dae09fb4ae2cc59d781d51cf4"),
        ("file", "/lib/modules/mtk_jpeg.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_jpeg.ko",
         "ed21111bd72e374aae6feb299d9c0b06d99eb23fc8fe19ef7659892015bbbd1a"),
        ("file", "/lib/modules/mtk_low_battery_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_low_battery_throttling.ko",
         "d321d8318c1b526ad94916d7ac96606f5af5817aa1ea2e96c91880c6aa03af3a"),
        ("file", "/lib/modules/mtk_md_power_throttling.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_md_power_throttling.ko",
         "47cd739c57fa3ee48b7675a3c7161d58c542581eb650d8288880df084c4e816b"),
        ("file", "/lib/modules/mtk_mdpm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_mdpm.ko",
         "bb27061a92c9bc37559b9da2d85a8d3db1303fbebe9ac62b23d00f55f1b8eb4c"),
        ("file", "/lib/modules/mtk_pbm.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_pbm.ko",
         "89a59abc0bebcbdc2a352c0a90ffc2ef47a124565670ed5e187ba8434234a36e"),
        ("file", "/lib/modules/mtk_peak_power_budget.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_peak_power_budget.ko",
         "9f9f32d88f9eacfd719b7f766764896255a51702b1c0306b8fe7d66a8baf161d"),
        ("file", "/lib/modules/mtk_perf_common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_perf_common.ko",
         "dd5e0d76c5566be956d96ccea572734c56d9fa45c5b5cb510f13602d36a0854d"),
        ("file", "/lib/modules/mtk_perf_ioctl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_perf_ioctl.ko",
         "8054afd841c1a30aabf0a21d4762695cfb2829d594ab7b7447d1948b84b2a3ad"),
        ("file", "/lib/modules/mtk_qos.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_qos.ko",
         "6df4debf29922ae9d18765969758e5b8e8b9c7c26b2e4e6849d017d0e4de7715"),
        ("file", "/lib/modules/mtk_rpmsg_mbox.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_rpmsg_mbox.ko",
         "6bdab448d478821a4e331bd25aed3f9e0e9b9fec56e7206b6998d4c8dea3a482"),
        ("file", "/lib/modules/mtk_sec_heap.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_sec_heap.ko",
         "df74ecfe90f97fbcd5ffeb452d6f0a79eb54141cfd193f2e5e8a8bb87154f5ad"),
        ("file", "/lib/modules/mtk_tinysys_ipi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_tinysys_ipi.ko",
         "0a77456b239e4bbcbe20399f4ed2ed973ea2b0932c89d1a95b06e3bc297bc2f1"),
        ("file", "/lib/modules/mtk_u_ether.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_u_ether.ko",
         "a9ff5604192663e5749423cb09af18117933873a731bd6f83593251b03583b6a"),
        ("file", "/lib/modules/mtk_usb_f_rndis.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/mtk_usb_f_rndis.ko",
         "bc4159435406388a1bdab726f6f4cfa91d1aaf09f62cbecef3329f2ceac6d3f8"),
        ("file", "/lib/modules/musb_boost.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/musb_boost.ko",
         "b3403005817761dce238543ffd2c17c0b92ca73c5cda376d6f7df04673a55244"),
        ("file", "/lib/modules/nfc_i2c.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/nfc_i2c.ko",
         "ce16dd3d4d5a6ed630840326dfec5d91ce2a818edf6b980112c20f4a2d269690"),
        ("file", "/lib/modules/perf_common_v.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/perf_common_v.ko",
         "66706f2b1dfae582feae7d9244be130682af4f5851cb23ba9c0d727ff096e758"),
        ("file", "/lib/modules/perf_helper.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/perf_helper.ko",
         "e3296e499b900d9f8eac62ff0a682e3f05f464f81c6b0340a609265ff2159682"),
        ("file", "/lib/modules/pmic_temp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/pmic_temp.ko",
         "2cdebb7cc16738463d1bc5abc4404304557b32fadf2496a439a28f8253190911"),
        ("file", "/lib/modules/pmsr.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/pmsr.ko",
         "8b64c314d452f9efc5123e6e6e89aed9fff418da21304a43d08660b89c2728ec"),
        ("file", "/lib/modules/powerhal_cpu_ctrl.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/powerhal_cpu_ctrl.ko",
         "1bbf5994010511ef83c6aed87ec6dad9953d2ea0681d4f8ba9546045152de2a6"),
        ("file", "/lib/modules/reboot-mode.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/reboot-mode.ko",
         "86bc86b9a1ecf06c4c741607b354057dfc5a0f84bdd02fdf252901cee2855dcf"),
        ("file", "/lib/modules/rfkill.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/rfkill.ko",
         "c25b2593693e72a27149e0e60798f94cf69065acf565d088fed631f7bd05b30c"),
        ("file", "/lib/modules/richtek_spm_cls.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/richtek_spm_cls.ko",
         "ba2d5ddb439e9fa6940d4665feaa4b5a6ab25aa8ee31a8edaab56634e31adb97"),
        ("file", "/lib/modules/rps_perf.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/rps_perf.ko",
         "7ddc13f47e805fe5f505136b9b00c02e014800d5a70f0f9bbaecc4c48f445c98"),
        ("file", "/lib/modules/scheduler.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/scheduler.ko",
         "1b71f0533faf977242cdae0f30712d2917a74fb7f8db3fb597b7bb6aa8b49e46"),
        ("file", "/lib/modules/scp.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/scp.ko",
         "2ab886f12b1a889f1006a24b559a64fff7a563d5df9313d4bdc4b3702dcdb223"),
        ("file", "/lib/modules/sec.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/sec.ko",
         "c8bbf25abdf59a40509d9eb5ce6c4ecd5b1c995b9fb63ba182026cd39509fca8"),
        ("file", "/lib/modules/sensorhub.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/sensorhub.ko",
         "b5fea8190c7257d380dc97a1daf2672c9d3b544b98a52841da2129557cd224a2"),
        ("file", "/lib/modules/simtray.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/simtray.ko",
         "4e0ad8f7d12543ec3c70d24523de1a5df724a4b151084bc50362c4c66c6fd32a"),
        ("file", "/lib/modules/snd-soc-audiodsp-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-audiodsp-common.ko",
         "432a6dc217f4a65aa14e891e9a128df2d2eda8207cb2c01e028b65d9c250e7af"),
        ("file", "/lib/modules/snd-soc-aw87xxx.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-aw87xxx.ko",
         "16677cc4dfce58ea090350558af896b66363e2ab60e1e6fac05755d435a82ab0"),
        ("file", "/lib/modules/snd-soc-fs1815.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-fs1815.ko",
         "13e01c5770bf646ee2b99979ece14390384187e98f25c55c13ea09f78ede7353"),
        ("file", "/lib/modules/snd-soc-mt6366.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mt6366.ko",
         "909cc5613b6dc3f35faf521338c1ea27a74a13e21403290610e13840b300c1dc"),
        ("file", "/lib/modules/snd-soc-mt6789-afe.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mt6789-afe.ko",
         "58a922f48c2cc2196a95ada22858fa60f8d57974bc2a218a45be64b81a3e4273"),
        ("file", "/lib/modules/snd-soc-mtk-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mtk-common.ko",
         "2d41330174871f984fc984fa6fc69eb1616b5e4631fc94dfbf75ce3c6c5b0152"),
        ("file", "/lib/modules/snd-soc-mtk-scp-ultra.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-mtk-scp-ultra.ko",
         "afaca9a572f4af1682b36ebb6e08f6ccca2b62e054f9c3158d13cedd05cc70a8"),
        ("file", "/lib/modules/snd-soc-rt5512.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-rt5512.ko",
         "67b91eb101b933c999163dc857bfccaf70d62e3d18c9bba9410707945bfab06c"),
        ("file", "/lib/modules/snd-soc-tfa98xx.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/snd-soc-tfa98xx.ko",
         "83b3dc4f29d1085cda1e6bf67ab0f922468bb845c613933e2743964d664edb80"),
        ("file", "/lib/modules/soc_temp_lvts.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/soc_temp_lvts.ko",
         "626dc31d0313a8711dfa334abaff630194117193ebcb11e2d70f1f9644f56ca2"),
        ("file", "/lib/modules/sspm_v3.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/sspm_v3.ko",
         "b67cbc05080e8788ef9db6675ba5c051d156ea7ac5ce803a7fb4ec36fb8f7261"),
        ("file", "/lib/modules/sub2af.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/sub2af.ko",
         "53cfbe3bca06e89a74907e1b77889fd1b921bd4b30c94e4b0866f1276f93b98d"),
        ("file", "/lib/modules/subaf.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/subaf.ko",
         "ed980db98257f0d7a8db48e55f223c7aa8052343bb9d5f5c83e8384e8afb9137"),
        ("file", "/lib/modules/switch_class.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/switch_class.ko",
         "a20c24222037135b99eb127063c62b667dcfa0c6d07ff59f65e6955e86ff0916"),
        ("file", "/lib/modules/syscon-reboot-mode.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/syscon-reboot-mode.ko",
         "8db895c00c41b280a7095641dd71072b423329c3f01bfd73181b59b13ea7f75e"),
        ("file", "/lib/modules/task_turbo.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/task_turbo.ko",
         "e869197f4f01bc6f1d6ba588fcd82a9eadec392b77037bff29bf76415caca270"),
        ("file", "/lib/modules/thermal-generic-adc.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal-generic-adc.ko",
         "48be263ed930ce4509876596db5d90787d52d9d31044c2bb63af13aab4028b3f"),
        ("file", "/lib/modules/thermal_interface.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal_interface.ko",
         "80676f372babcdee83ea4ebb168f19024ffae0160a4ff50b73ae35c7432e26d1"),
        ("file", "/lib/modules/thermal_trace.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/thermal_trace.ko",
         "59e10f513f5654190383b1928436ed9fa5a628f0cc3078e0ad09ebc16c3d4749"),
        ("file", "/lib/modules/tms_device_modules.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/tms_device_modules.ko",
         "a33d17a3d8bc22c3a9131db1af9353c55819bc8d8a75a8689e36ae93030b7069"),
        ("file", "/lib/modules/touch_boost.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/touch_boost.ko",
         "cc567495dc34a42efc3bb5ef1ad5b01b7d5f912d4289061f6ca59cfe6834e46e"),
        ("file", "/lib/modules/trace_mmstat.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/trace_mmstat.ko",
         "47ca2e3aad95786c35138c513b9580513910b961df55b8d798854aa10a356c14"),
        ("file", "/lib/modules/trusted_mem.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/trusted_mem.ko",
         "10cdf7cdd0cee75fcea96809951a0c1d7b55d000903b9dca3bfc0ac85ffcfabf"),
        ("file", "/lib/modules/ts_scp_common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/ts_scp_common.ko",
         "0e3c04083cc547663b1dd6963f791a1c58dbb12c21cdbbe69f9ea822761b3ef5"),
        ("file", "/lib/modules/tui-common.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/tui-common.ko",
         "a4c5010229937fdbff8cf432d85277a7ab1b4f42d5b3d54bd5a76d42b8e134c4"),
        ("file", "/lib/modules/uload_ind.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/uload_ind.ko",
         "aeba120e60f85cd58b7f26a93758385196431e05dc73a7b2271f61739ce8eb19"),
        ("file", "/lib/modules/vdec-fmt.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/vdec-fmt.ko",
         "09de377a836bf8308be948ce7c14f8282eea068a59e6af8ae6831f246fa39a2a"),
        ("file", "/lib/modules/vip_engine.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/vip_engine.ko",
         "a568e22bf296969336357273007922de2ca69e76db46614f18d3fb30e8180177"),
        ("file", "/lib/modules/widevine_driver.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/widevine_driver.ko",
         "d0cd461fffcaed8387c19c8e291982fd1c1b24fcdfc205b1b0574bcaa78c19c0"),
        ("file", "/lib/modules/wlan_drv_gen4m_6789.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wlan_drv_gen4m_6789.ko",
         "7885a4142142ca86befb89699af2461f5190e82ec79c41cb56be08d37089193e"),
        ("file", "/lib/modules/wmt_chrdev_wifi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wmt_chrdev_wifi.ko",
         "662bb3a3f2b495cd2355a39b2ea09f57c865de42863c76af11a18e0252122060"),
        ("file", "/lib/modules/wmt_drv.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/wmt_drv.ko",
         "5abec610d58feb7b96041cd6de6b5d3ead5b116b6c07cae70ddcece5a8ee8847"),
        ("file", "/lib/modules/xiaomi.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/xiaomi.ko",
         "b68ae1b2f4c283ad9d1eb640ed89a0a50700613c7cba00f6bbe62a48271e762e"),
        ("file", "/lib/modules/xiaomi_spi_tee.ko",
         "device/xiaomi/emerald-kernel/vendor_dlkm/xiaomi_spi_tee.ko",
         "15677092a3b21e102670a08a20d04ecd8e20c2332afaec0c9066220ff89a5a33"),
        # Module lists as in the 122 vendor_dlkm image: modules.load 183 -> 180 (dropped
        # metis, mi_schedule, mtk-swpm-dbg-v6789), modules.dep (absolute
        # /vendor_dlkm/lib/modules/ paths), alias and softdep regenerated by depmod on the
        # same 199 modules. modules.load and modules.softdep are stock inline files.
        ("file", "/lib/modules/modules.load",
         "device/xiaomi/emerald-kernel/vendor_dlkm/modules.load",
         "d097e27143d2904607751efe30639db9d9871c32748864e16b3543bee3158bb9"),
        ("file", "/lib/modules/modules.dep",
         "device/xiaomi/emerald-kernel/vendor_dlkm/modules.dep",
         "e4d9e7e6f674de1a850026e63642ef656fd610972aab254f5879342262847075"),
        ("file", "/lib/modules/modules.alias",
         "device/xiaomi/emerald-kernel/vendor_dlkm/modules.alias",
         "6379e85e3460c17513ce264c55dfd43bfef826c82b07e3a357fa669d573fedae"),
        ("file", "/lib/modules/modules.softdep",
         "device/xiaomi/emerald-kernel/vendor_dlkm/modules.softdep",
         "d3f2b4c468193c9e5efdb430a20dbe5e9c3296e2663e53755a0181ff8a778bb3"),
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
    blk = BLOCK

    def fits(blocks):
        out = run("python3", AVBTOOL, "add_hashtree_footer", "--calc_max_image_size",
                  "--partition_size", str(blocks * blk), *args)
        return int(out) >= data_size

    lo = (stock_size + blk - 1) // blk
    if fits(lo):
        return lo * blk
    # Binary search: with 199 modules the image grows from 15 to 60 MB (11k blocks), and
    # walking them one by one takes minutes.
    hi = lo
    step = 1
    while not fits(hi):
        lo = hi + 1
        hi += step
        step *= 2
    while lo < hi:
        mid = (lo + hi) // 2
        if fits(mid):
            hi = mid
        else:
            lo = mid + 1
    return lo * blk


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
        # Any compact layout is fine (compressed, flat plain or flat inline, as the stock
        # modules.load/modules.softdep): the new data is appended and the inode becomes
        # flat plain, the old blocks are left unused.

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
