import sys
sys.path.insert(0, r"C:\Users\marek\Desktop\testa\DataCoreBot")
import mobilni_app
d = mobilni_app._parse_desktop_line_file(r"C:\Users\marek\Desktop\testa\DataCoreBot\mobilni_linky\336_auto.txt", "336_auto.txt")
out = "smer=" + repr(d["smer"]) + "\nfirst=" + repr(d["stops"][0]["display"]) + "\nlast=" + repr(d["stops"][-1]["display"]) + "\n"
with open(r"C:\Users\marek\AppData\Local\Temp\kilo\smer_result.txt", "w", encoding="utf-8") as f:
    f.write(out)
print("OK")
