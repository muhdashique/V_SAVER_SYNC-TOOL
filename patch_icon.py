"""
patch_icon.py - Copies exe to temp, patches icon, copies back
Run as Administrator
"""
import sys, os, struct, ctypes, shutil, stat

EXE_PATH = r"dist\vsaver\vsaver.exe"
ICO_PATH = r"vcare.ico"

for path in [EXE_PATH, ICO_PATH]:
    if not os.path.exists(path):
        print(f"ERROR: Not found -> {os.path.abspath(path)}")
        sys.exit(1)

# Remove read-only flag if set
def force_writable(path):
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)

force_writable(EXE_PATH)

# Copy to temp location, patch there, copy back
import tempfile
tmp = tempfile.mktemp(suffix=".exe")
shutil.copy2(EXE_PATH, tmp)
print(f"Working on temp copy: {tmp}")

ico_data = open(ICO_PATH, "rb").read()
_, _, count = struct.unpack_from("<HHH", ico_data, 0)
grp = struct.pack("<HHH", 0, 1, count)

kernel32 = ctypes.windll.kernel32
RT_ICON       = 3
RT_GROUP_ICON = 14
LANG_EN       = 0x0409

handle = kernel32.BeginUpdateResourceW(tmp, False)
if not handle:
    err = ctypes.get_last_error()
    print(f"ERROR: Cannot open temp file. Code: {err}")
    sys.exit(1)

for i in range(count):
    e = 6 + i * 16
    w, h, cc, r, pl, bc, size, off = struct.unpack_from("<BBBBHHII", ico_data, e)
    img = ico_data[off: off + size]
    kernel32.UpdateResourceW(handle, RT_ICON, i + 1, LANG_EN, img, len(img))
    grp += struct.pack("<BBBBHHiH", w, h, cc, 0, pl, bc, size, i + 1)

kernel32.UpdateResourceW(handle, RT_GROUP_ICON, 1, LANG_EN, grp, len(grp))

if not kernel32.EndUpdateResourceW(handle, False):
    err = ctypes.get_last_error()
    print(f"ERROR: EndUpdateResource failed. Code: {err}")
    os.remove(tmp)
    sys.exit(1)

# Replace original with patched copy
shutil.move(tmp, EXE_PATH)
print("\n✅ Icon patched successfully!")
print("\nRun this to refresh Explorer:")
print("   ie4uinit.exe -show")