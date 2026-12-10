import subprocess
import re
import os
import shutil
from PyQt6.QtCore import QProcess

# Only warn once per session to avoid spamming when nbfc/sensors are missing
_nbfc_warned = False
_sensors_warned = False


def _parse_power_watts(sensors_output):
    """Pick the most meaningful power reading (in watts) from lm-sensors.

    Priority:
      1. AMD APU package power ("PPT: X W"), which reflects total socket power.
      2. The first non-zero powerN reading (e.g. battery discharge or a dGPU).
      3. The first powerN reading even if it is zero.
    This avoids always reading 0.00 W from BAT0's power1 while on AC power.
    """
    ppt_match = re.search(r"PPT:\s+([\d.]+)\s*W", sensors_output)
    if ppt_match:
        return ppt_match.group(1)

    readings = re.findall(r"power\d+:\s+([\d.]+)\s*W", sensors_output)
    for value in readings:
        try:
            if float(value) > 0.0:
                return value
        except ValueError:
            continue
    if readings:
        return readings[0]
    return "n/a"


def get_system_readings():
    global _nbfc_warned, _sensors_warned
    # Get temperature and fan speed from NBFC
    try:
        output = subprocess.check_output(["nbfc", "status", "-a"], text=True)
    except subprocess.CalledProcessError:
        temp, fan_speed, profile = "n/a", "n/a", "n/a"
        if not _nbfc_warned:
            _nbfc_warned = True
            print("NBFC service not running. Start it or select a config in the app (e.g. Lenovo ThinkPad T14 Gen2).")
    except FileNotFoundError:
        temp, fan_speed, profile = "n/a", "n/a", "n/a"
        if not _nbfc_warned:
            _nbfc_warned = True
            print("nbfc not found. Install it for fan control (the installer can do this).")
    else:
        temperature_match = re.search(r"Temperature\s+:\s+(\d+\.?\d*)", output)
        current_match = re.search(
            r"Current Fan Speed\s+:\s+(\d+\.?\d*)", output
        )
        target_match = re.search(r"Target Fan Speed\s+:\s+(\d+\.?\d*)", output)
        current_profile_match = re.search(
            r"Selected Config Name\s+:\s+(.*?)$", output, re.MULTILINE
        )

        temp = temperature_match.group(1) if temperature_match else "n/a"
        profile = (
            current_profile_match.group(1) if current_profile_match else "n/a"
        )

        current_speed = current_match.group(1) if current_match else None
        target_speed = target_match.group(1) if target_match else None

        # Some NBFC configs cannot read the real fan speed and always report
        # 0. In that case fall back to the *target* speed (what the service
        # wants now). Never use "Requested", which can keep a stale value
        # from a previous manual setting even when auto control is on.
        fan_speed = current_speed if current_speed is not None else "n/a"
        try:
            if fan_speed == "n/a" or float(fan_speed) == 0.0:
                if target_speed is not None and float(target_speed) > 0.0:
                    fan_speed = target_speed
        except (ValueError, TypeError):
            pass

    # Get power consumption data using sensors (lm-sensors)
    try:
        sensors_output = subprocess.check_output(["sensors"], text=True)
        power = _parse_power_watts(sensors_output)
    except (subprocess.CalledProcessError, FileNotFoundError):
        power = "n/a"
        if not _sensors_warned:
            _sensors_warned = True
            print("Power data unavailable (install lm-sensors and run 'sensors-detect' for optional power readout).")
    return temp, fan_speed, profile, power


def apply_tdp_settings(current_profile, callback=None, parent=None):
    """Apply TDP settings using QProcess for non-blocking execution.

    Args:
        current_profile: Profile dictionary with TDP settings
        callback: Optional callback function(success, message) to call when complete
        parent: Parent QObject to own the QProcess (prevents garbage collection)
    """
    if current_profile:
        # pkexec resets PATH to /usr/sbin:/usr/bin:/sbin:/bin, so a bare
        # "ryzenadj" is not found when installed via Snap (/snap/bin). Use the
        # resolved absolute path; it also matches the polkit action's exec.path.
        ryzenadj_path = shutil.which("ryzenadj") or "/usr/bin/ryzenadj"
        command = [ryzenadj_path]

        # Basic settings always included (ryzenadj expects milliwatts)
        if "fast-limit" in current_profile:
            command.extend([f"--fast-limit={current_profile['fast-limit'] * 1000}"])
        if "slow-limit" in current_profile:
            slow_mw = current_profile["slow-limit"] * 1000
            command.extend([f"--slow-limit={slow_mw}"])
            # STAPM is the sustained/average package limit; set it so the
            # selected TDP is actually enforced long-term instead of the
            # firmware default.
            command.extend([f"--stapm-limit={slow_mw}"])
            # Cap the APU/iGPU power too. By default this stays at a much
            # higher firmware value (e.g. 37.5W), which is what makes the
            # power readout spike well above the chosen TDP under GPU load.
            command.extend([f"--apu-slow-limit={slow_mw}"])

        # Advanced settings only if provided. ryzenadj's --slow-time is in
        # seconds, so do NOT multiply it by 1000.
        slow_time = current_profile.get("slow-time")
        if slow_time:
            command.extend([f"--slow-time={slow_time}"])

        # Other advanced parameters
        for key in ["tctl-temp", "apu-skin-temp"]:
            if key in current_profile:
                command.extend([f"--{key}={current_profile[key]}"])

        # Performance mode flags
        if current_profile.get("power-saving"):
            command.append("--power-saving")
        elif current_profile.get("max-performance"):
            command.append("--max-performance")

        print(f"Applying TDP settings with command: pkexec {' '.join(command)}")

        # Create QProcess for non-blocking execution with parent to prevent GC
        process = QProcess(parent)

        # Store callback for when process finishes
        def on_finished(exit_code, exit_status):
            if exit_code == 0 and exit_status == QProcess.ExitStatus.NormalExit:
                print("TDP settings applied successfully")
                if callback:
                    callback(True, "TDP settings applied successfully")
            else:
                error_msg = f"Error applying TDP settings (exit code: {exit_code})"
                stderr = process.readAllStandardError().data().decode('utf-8', errors='ignore')
                if stderr:
                    error_msg += f": {stderr}"
                print(error_msg)
                if callback:
                    callback(False, error_msg)
            # Clean up process after finished
            process.deleteLater()

        process.finished.connect(on_finished)

        # Start the process with pkexec
        process.start("pkexec", command)

        # Note: We don't return True/False immediately since it's async
        # Callback will be called when process completes
        return None

    if callback:
        callback(False, "No profile selected")
    return False, "No profile selected"


def apply_fan_profile(profile_name, callback=None, parent=None):
    """Apply a fan profile by name with nbfc command using QProcess.

    Args:
        profile_name: Name of the fan profile to apply
        callback: Optional callback function(success, message) to call when complete
        parent: Parent QObject to own the QProcess (prevents garbage collection)
    """
    # Use the profile name (without extension) with nbfc config command
    profile_name = os.path.splitext(os.path.basename(profile_name))[0]

    print(f"Applying fan profile: {profile_name}")

    # Create QProcess for non-blocking execution with parent to prevent GC
    process = QProcess(parent)

    def on_finished(exit_code, exit_status):
        if exit_code == 0 and exit_status == QProcess.ExitStatus.NormalExit:
            msg = f"Fan profile '{profile_name}' applied successfully"
            print(msg)
            if callback:
                callback(True, msg)
        else:
            error_msg = f"Error applying fan profile '{profile_name}' (exit code: {exit_code})"
            stderr = process.readAllStandardError().data().decode('utf-8', errors='ignore')
            if stderr:
                error_msg += f": {stderr}"
            print(error_msg)
            if callback:
                callback(False, error_msg)
        # Clean up process after finished
        process.deleteLater()

    process.finished.connect(on_finished)

    # Start the process with pkexec
    process.start("pkexec", ["nbfc", "config", "-a", profile_name])

    return None