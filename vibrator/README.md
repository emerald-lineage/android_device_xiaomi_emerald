# Emerald haptics

The HAL supports both emerald haptic controllers: aw8622x (i2c 6-005a, awinic
sysfs) and fs3001 (i2c 6-0034, foursemi sysfs). At the first request it selects
the first controller whose five writable control nodes exist (aw8622x first,
then fs3001) and logs `Selected haptic controller: ...`; fs3001 uses `vbat_mode`
where aw8622x uses `ram_vbat_comp`. If neither controller is writable it logs
`No writable haptic controller found (checked 6-005a and 6-0034)` and returns
EX_ILLEGAL_STATE. Both controllers share the same RAM wave IDs and primitives.

The HAL uses the original RAM firmware: wave 1 for CLICK, wave 8 for
LIGHT_TICK, wave 9 for LOW_TICK, and the original looping wave 11 for on().
CLICK and HEAVY_CLICK differ in hold duration. DOUBLE_CLICK is explicitly
composed from two clicks. Unimplemented chirps are reported as unsupported.

Every waveform runs at full nominal drive when scale=1; there is no hidden
per-effect gain multiplier. Android's primitive scale, EffectStrength and user
intensity settings supply attenuation. Zero scale produces no motor drive.
The framework owns category settings; the HAL never reads or changes those
settings. The existing Settings overlay enables the system's intensity sliders.

FF_PERIODIC is unsuitable on this stock driver: it remaps waveform IDs, queues
playback and gain independently, and floors magnitude to 30/128. Synchronous
LED RAM playback preserves arbitrary 0..128 gain, including weak scales. Logical nonzero amplitudes map monotonically with the perceptual sqrt curve
`30 + round(sqrt(scale) * 98)` into the stock actuator working range 30..128;
zero remains exactly zero. This preserves the original driver's minimum-drive
threshold without flattening every weak request to one gain level.
The original driver's brightness callback restores its saved F0 trim on play.
The HAL never reads measurement nodes or modifies F0/OSC calibration or RAM
firmware. Each waveform retains its stock sample/drive/braking shape.

Battery compensation uses the driver's original 4200mV reference, bounded to
the gain endpoint's nominal maximum of 128. Battery voltage is sampled every
30 seconds on a separate thread. Both the battery getter and the haptic
vbat ADC can take ~30ms; neither runs on a keypress/amplitude update. Until the
first valid voltage sample, compensation uses the neutral 4200mV reference.

A single playback worker handles timelines and cancellable waits. Replacement
and off() interrupt pending delays without leaving sleepers or stale callbacks.
Long on() vibrations use the original repeating waveform and change gain without
restarting it. Sysfs permissions/labels are limited to the five control files
of each controller (ten in total); battery access is read-only. IVibrator is
declared at the implemented AIDL V2. Info-level logs report the selected
controller, RAM wave/envelope, scale and compensated gain.

## Verification

`tests/haptics_math_test.cpp` checks zero, monotonic amplitude/compensation,
saturation and finite scale validation; it can run on a host with ASan/UBSan.
`tests/hal_client.cpp` is a device integration test against the actual binder HAL.
It produces short vibrations and checks supported/unsupported requests, zero and
small scales, composition callbacks, dynamic amplitude, cancellation and rapid
replacement. Build the client against the same frozen AIDL V2 as the HAL.

The 15/20/30ms profile timings are nominal playback holds, not accelerometer
measurements. I2C setup and the stock driver's braking/standby waits add latency.
The RAM LOW_TICK implementation is a device approximation; no wide-band
frequency or PWLE capability is advertised.
