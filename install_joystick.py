"""
install_joystick.py - adds the joystick_actions hooks to Giya's main.py and
server.py IN PLACE, keeping everything else in those files as it is.

Run on Giya, in ~/pi_assistant, with joystick_actions.py next to it:
    python3 install_joystick.py

- Backs both files up to backup_joystick_<time>/ first.
- Safe to run twice: files already hooked are left alone.
- If a hook point cannot be found, or a file no longer compiles, nothing is
  changed (originals restored) and it says why.
"""
import os
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MARK = "# joystick_actions hook"


def hook_main(src):
    if MARK in src:
        return src, "already hooked"
    m_btn = re.search(r"^([ \t]*)elif etype == 1:[ \t]*\n", src, re.M)
    m_axis = re.search(r"^([ \t]*)if etype == 2:[ \t]*\n", src, re.M)
    if not m_btn or not m_axis:
        raise RuntimeError("main.py: joystick event handling "
                           "('if etype == 2:' / 'elif etype == 1:') not found")
    ind_b = m_btn.group(1) + "    "
    ind_a = m_axis.group(1) + "    "
    btn = (f"{ind_b}{MARK}: buttons 4/3/0/1 (obstacle, mode, run, loop)\n"
           f"{ind_b}try:\n"
           f"{ind_b}    import joystick_actions\n"
           f"{ind_b}    if joystick_actions.handle(number, value):\n"
           f"{ind_b}        continue\n"
           f"{ind_b}except Exception as _je:\n"
           f"{ind_b}    print(f\"[JOY] action error: {{_je}}\")\n")
    ax = (f"{ind_a}{MARK}: stick use while 1/3 held\n"
          f"{ind_a}try:\n"
          f"{ind_a}    import joystick_actions\n"
          f"{ind_a}    joystick_actions.axis(number, value)\n"
          f"{ind_a}except Exception:\n"
          f"{ind_a}    pass\n")
    # insert the later one first so the earlier offset stays valid
    for m, block in sorted([(m_btn, btn), (m_axis, ax)],
                           key=lambda x: x[0].end(), reverse=True):
        src = src[:m.end()] + block + src[m.end():]
    return src, "hooked"


def hook_server(src):
    if MARK in src:
        return src, "already hooked"
    # The line in the obstacle route that tells the ESP32 HARDWARE:ON/OFF.
    # Matched loosely, so small differences in how it is written still work.
    m = re.search(r"^([ \t]*)send_to_esp32\(.*HARDWARE:.*\)[ \t]*\n", src, re.M)
    if not m:
        raise RuntimeError("server.py: the obstacle route's "
                           "send_to_esp32(...HARDWARE...) line was not found")
    ind = m.group(1)
    block = (f"{ind}{MARK}: announce the app's obstacle switch too\n"
             f"{ind}try:\n"
             f"{ind}    import joystick_actions\n"
             f"{ind}    joystick_actions._say(\"Obstacle avoidance \" +\n"
             f"{ind}                          (\"on\" if hardware_enabled else \"off\"))\n"
             f"{ind}except Exception as _je:\n"
             f"{ind}    print(f\"[HARDWARE] announce failed: {{_je}}\")\n")
    return src[:m.end()] + block + src[m.end():], "hooked (app switch announces)"


def main():
    os.chdir(HERE)
    if not os.path.isfile("joystick_actions.py"):
        sys.exit("joystick_actions.py must be in this folder")
    files = {"main.py": hook_main, "server.py": hook_server}
    for f in files:
        if not os.path.isfile(f):
            sys.exit(f"{f} not found - run this inside ~/pi_assistant")
    backup = f"backup_joystick_{time.strftime('%Y%m%d_%H%M%S')}"
    n = 1
    while os.path.exists(backup):              # never overwrite an older backup
        n += 1
        backup = f"backup_joystick_{time.strftime('%Y%m%d_%H%M%S')}_{n}"
    os.makedirs(backup)
    for f in files:
        shutil.copy2(f, os.path.join(backup, f))

    try:
        for f, fn in files.items():
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            new, msg = fn(src)
            if new != src:
                compile(new, f, "exec")          # check first, in memory
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(new)
            print(f"{f}: {msg}")
        with open("joystick_actions.py", encoding="utf-8") as fh:
            compile(fh.read(), "joystick_actions.py", "exec")
    except Exception as e:
        for f in files:
            shutil.copy2(os.path.join(backup, f), f)
        sys.exit(f"NOT installed, files restored: {e}")
    print(f"done - backups in {backup}/ . Now: sudo systemctl restart piassistant")


if __name__ == "__main__":
    main()
