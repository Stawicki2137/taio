"""Pomiary czasu programu taio do sekcji Testy sprawozdania.

Uzycie (z glownego katalogu TAIO):
    py bench.py                      wszystkie serie T1..T6
    py bench.py --serie T1 T6        wybrane serie
    py bench.py --pilot              szybki przebieg kontrolny (male zakresy)
    .\\Exe\\bench.exe ...             to samo bez instalowania Pythona

Program taio jest szukany kolejno jako Exe/taio(.exe) i taio(.exe) w biezacym
katalogu (inna sciezka: --taio). Dane tworzy generator gen (gen.c), jesli
zostanie znaleziony w tych samych miejscach (lub podany opcja --gen);
w przeciwnym razie uzywany jest generator wbudowany, ktory zapisuje pliki
identyczne bajt w bajt z plikami gen. Plik danych mozna tez zapisac bez
pomiarow:  py bench.py --generuj rodzina n k R bity porzadek ziarno plik

Dla kazdego punktu pomiarowego skrypt generuje plik z R zbiorami tej samej
wielkosci, uruchamia na nim taio i mierzy czas calego uruchomienia.
Czas na jeden zbior = (czas uruchomienia - T0) / R, gdzie T0 to czas startu
programu zmierzony na trywialnym pliku. R jest zwiekszane, dopoki uruchomienie
nie trwa co najmniej 0,5 s. Uruchomienie krotsze niz 2 s jest powtarzane:
pierwszy przebieg to rozgrzewka, wynik to mediana trzech kolejnych.
Kazdy plik wynikowy jest sprawdzany (pokrycie zbioru, sumy, porzadek, delta).
Seria T6 uruchamia A i D na tych samych zbiorach i porownuje ich rozpietosci
(sprawdza przy tym, ze D nigdy nie jest gorszy od A).

Wyniki: katalog wyniki/ (CSV na serie + srodowisko.txt). Pliki robocze:
katalog robocze/, usuwane po kazdym pomiarze. Tylko biblioteka standardowa.
"""
import argparse
import csv
import datetime
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

EXE = ".exe" if os.name == "nt" else ""
TARGET_RUN_S = 0.5      # minimalny czas uruchomienia (amortyzacja startu procesu)
REPEAT_BELOW_S = 2.0    # krotsze uruchomienia sa powtarzane (mediana z 3)
FILE_BUDGET = 40_000_000  # przyblizony limit znakow w pliku wejsciowym
R_CAP = 2_000_000
MAX_CHECKED_SETS = 20_000
TIMEOUT_S = 3600

COLUMNS = ["seria", "alg", "rodzina", "porzadek", "n", "k", "bity", "ziarno", "R",
           "powtorzen", "t_uruch_s", "t0_s", "t_na_zbior_s", "sprawdzono",
           "odsetek_brak", "delta_sr", "delta_amax_sr", "odsetek_delta0"]
COLUMNS_T6 = ["seria", "n", "k", "bity", "ziarno", "zbiorow", "R_A", "R_D",
              "t_A_s", "t_D_s", "odsetek_A_opt", "odsetek_opt0",
              "dA_amax_sr", "dD_amax_sr", "iloraz_med", "iloraz_max"]


# ---------------------------------------------------------------------------
# Generator wbudowany: wierna kopia gen.c (te same argumenty -> ten sam plik).

MASK64 = (1 << 64) - 1


class SplitMix64:
    def __init__(self, seed):
        self.state = seed & MASK64

    def next(self):
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK64
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
        return z ^ (z >> 31)

    def below(self, bound):
        """Liczba jednostajnie z [0, bound), bez obciazenia modulo."""
        limit = MASK64 - (MASK64 % bound + 1) % bound
        while True:
            x = self.next()
            if x <= limit:
                return x % bound

    def bits_positive(self, bits):
        """Liczba jednostajnie z [1, 2^bits - 1], 1 <= bits <= 64."""
        return 1 + self.below(MASK64 if bits == 64 else (1 << bits) - 1)


def gen_pes(n, k):
    return [k] * (n - 1) + [k * (n + 1)]


def gen_los(rng, n, k, bits):
    a = [rng.bits_positive(bits) for _ in range(n)]
    remainder = sum(x % k for x in a) % k
    if remainder:
        if a[-1] > remainder:
            a[-1] -= remainder
        else:
            a[-1] += k - remainder
    return a


def gen_idealny(rng, n, k, bits):
    weight_limit = 1 << 16
    base, extra = divmod(n, k)
    a = [rng.bits_positive(bits) for _ in range(base + (extra > 0))]
    target = sum(a)
    if target > MASK64 // weight_limit:
        raise ValueError("Wartosci przekraczaja zakres 64 bitow.")
    for j in range(1, k):
        size = base + (j < extra)
        weights = [1 + rng.below(weight_limit) for _ in range(size)]
        total = sum(weights)
        part = [target * w // total for w in weights]
        part[rng.below(size)] += target - sum(part)
        a.extend(part)
    for i in range(n - 1, 0, -1):
        j = rng.below(i + 1)
        a[i], a[j] = a[j], a[i]
    return a


def gen_big(rng, bits):
    count = (bits + 31) // 32
    value = 0
    for i in range(count):
        value |= (rng.next() >> 32) << (32 * i)
    return value & ((1 << bits) - 1)


def generate_file(family, n, k, sets, bits, order, seed, path):
    if family not in ("pes", "los", "idealny") or order not in ("los", "nier", "niem"):
        raise ValueError("rodzina: pes | los | idealny, porzadek: los | nier | niem")
    if k < 2 or n < k or sets < 1 or not 1 <= bits <= 4096:
        raise ValueError("Wymagane: k >= 2, n >= k, R >= 1, 1 <= bity <= 4096.")
    if family == "idealny" and bits > 40:
        raise ValueError("Rodzina idealny wymaga bity <= 40.")
    big = family == "los" and bits > 64
    if big and order != "los":
        raise ValueError("Dla bity > 64 dostepny jest tylko porzadek los.")
    rng = SplitMix64(seed)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write(f"{sets}\n")
        for _ in range(sets):
            if big:
                values = [gen_big(rng, bits) for _ in range(n)]
            elif family == "pes":
                values = gen_pes(n, k)
            elif family == "los":
                values = gen_los(rng, n, k, bits)
            else:
                values = gen_idealny(rng, n, k, bits)
            if order == "nier":
                values.sort(reverse=True)
            elif order == "niem":
                values.sort()
            f.write(" ".join(map(str, values)))
            f.write("\n")


# ---------------------------------------------------------------------------
# Sprawdzanie plikow wynikowych.

def parse_line(line):
    return [int(x) for x in line.split()]


def mean_value(values):
    total = sum(values)
    try:
        return total / len(values)
    except OverflowError:  # liczby wieksze niz zakres float
        return total // len(values)


def check_output(path, mode, k, expected_sets):
    """Sprawdza plik wynikowy taio. Zwraca statystyki oraz liste trojek
    (suma zbioru, a_max, delta) dla co najwyzej MAX_CHECKED_SETS pierwszych
    zbiorow."""
    with open(path, "r", encoding="ascii") as f:
        header = f.readline().split()
        if header != [str(expected_sets), str(k)]:
            raise ValueError(f"{path}: zly naglowek {header}")
        checked = brak = zero = 0
        deltas, ratios, sets = [], [], []
        for i in range(min(expected_sets, MAX_CHECKED_SETS)):
            if i > 0 and f.readline().strip() != "":
                raise ValueError(f"{path}: brak pustej linii przed zbiorem {i + 1}")
            total, *elems = parse_line(f.readline())
            if total != sum(elems):
                raise ValueError(f"{path}: zla suma zbioru {i + 1}")
            line = f.readline()
            checked += 1
            if line.strip() == "BRAK":
                # BRAK jest poprawny tylko dla n < k (takich danych nie generujemy)
                if mode != "D" or len(elems) >= k:
                    raise ValueError(f"{path}: nieoczekiwany BRAK w zbiorze {i + 1}")
                brak += 1
                continue
            parts = []
            for _ in range(k):
                s, *members = parse_line(line)
                if not members or s != sum(members) or members != sorted(members, reverse=True):
                    raise ValueError(f"{path}: zly podzbior w zbiorze {i + 1}")
                parts.append((s, members))
                line = f.readline()
            delta = int(line)
            sums = [s for s, _ in parts]
            members = [m for _, ms in parts for m in ms]
            if sorted(members) != sorted(elems):
                raise ValueError(f"{path}: podzbiory nie pokrywaja zbioru {i + 1}")
            if any(parts[j][1] < parts[j + 1][1] for j in range(k - 1)):
                raise ValueError(f"{path}: zly porzadek podzbiorow w zbiorze {i + 1}")
            if delta != max(sums) - min(sums):
                raise ValueError(f"{path}: zla roznica w zbiorze {i + 1}")
            a_max = max(elems)
            if mode == "A" and delta > a_max:
                raise ValueError(f"{path}: naruszona gwarancja delta <= a_max")
            deltas.append(delta)
            sets.append((total, a_max, delta))
            zero += delta == 0
            if a_max > 0:
                ratios.append(delta / a_max)
    found = checked - brak
    stats = {
        "sprawdzono": checked,
        "odsetek_brak": brak / checked,
        "delta_sr": mean_value(deltas) if deltas else "",
        "delta_amax_sr": statistics.fmean(ratios) if ratios else "",
        "odsetek_delta0": zero / found if found else "",
    }
    return stats, sets


# ---------------------------------------------------------------------------
# Pomiary.

class Bench:
    def __init__(self, args):
        self.taio = str(Path(args.taio).resolve())
        self.gen = str(Path(args.gen).resolve()) if args.gen else None
        self.work = Path(args.robocze)
        self.work.mkdir(parents=True, exist_ok=True)
        self.keep = args.zostaw
        self.t0 = 0.0
        self.last_sets = []

    def generate(self, family, n, k, sets, bits, order, seed, path):
        if self.gen:
            subprocess.run([self.gen, family, str(n), str(k), str(sets), str(bits), order,
                            str(seed), str(path)], check=True)
        else:
            generate_file(family, n, k, sets, bits, order, seed, path)

    def run_taio(self, mode, path, k):
        start = time.perf_counter()
        proc = subprocess.run([self.taio, mode, str(path), str(k)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              timeout=TIMEOUT_S)
        elapsed = time.perf_counter() - start
        if proc.returncode != 0:
            raise RuntimeError(f"taio {mode} {path} {k}: {proc.stderr.decode(errors='replace')}")
        return elapsed

    def measure_run(self, mode, path, k):
        first = self.run_taio(mode, path, k)
        if first >= REPEAT_BELOW_S:
            return first, 1
        return statistics.median(self.run_taio(mode, path, k) for _ in range(3)), 3

    def measure_t0(self):
        path = self.work / "t0.txt"
        path.write_bytes(b"1\n1 1\n")
        for _ in range(3):
            self.run_taio("A", path, 2)
        self.t0 = statistics.median(self.run_taio("A", path, 2) for _ in range(21))
        self.remove(path)
        return self.t0

    def remove(self, path):
        if not self.keep:
            for p in (path, path.with_name(path.stem + "_output.txt")):
                p.unlink(missing_ok=True)

    def point(self, series, mode, family, n, k, bits, order, seed, r_min, r_max=None):
        if r_max is None:
            # limit rozmiaru pliku; dla duzych n co najmniej 3 zbiory
            digits = len(str(k * (n + 1))) if family == "pes" else int(bits * 0.302) + 2
            r_max = min(R_CAP, max(3, FILE_BUDGET // (n * digits)))
            r_min = min(r_min, r_max)
        path = self.work / f"{series}_{mode}_{family}_{order}_n{n}_k{k}_b{bits}.txt"
        R = r_min
        while True:
            self.generate(family, n, k, R, bits, order, seed, path)
            t_run, reps = self.measure_run(mode, path, k)
            if t_run >= TARGET_RUN_S or R >= r_max:
                break
            per_set = max(t_run - self.t0, 1e-4) / R
            R = min(r_max, max(2 * R, math.ceil(1.2 * TARGET_RUN_S / per_set)))
        stats, self.last_sets = check_output(path.with_name(path.stem + "_output.txt"),
                                             mode, k, R)
        self.remove(path)
        row = {"seria": series, "alg": mode, "rodzina": family, "porzadek": order,
               "n": n, "k": k, "bity": bits, "ziarno": seed, "R": R, "powtorzen": reps,
               "t_uruch_s": f"{t_run:.6f}", "t0_s": f"{self.t0:.6f}",
               "t_na_zbior_s": f"{max(t_run - self.t0, 0.0) / R:.6e}"}
        row.update(stats)
        for key in ("odsetek_brak", "delta_sr", "delta_amax_sr", "odsetek_delta0"):
            if isinstance(row[key], float):
                row[key] = f"{row[key]:.6g}"
        print(f"  {series} {mode} {family:7} {order:4} n={n:<8} k={k:<3} b={bits:<5} "
              f"R={R:<8} t/zbior={float(row['t_na_zbior_s']):.3e} s  "
              f"delta0={row['odsetek_delta0']}", flush=True)
        return row


class CsvOut:
    def __init__(self, path, columns):
        self.file = open(path, "w", newline="", encoding="ascii")
        self.writer = csv.DictWriter(self.file, fieldnames=columns)
        self.writer.writeheader()

    def write(self, row):
        self.writer.writerow(row)
        self.file.flush()

    def close(self):
        self.file.close()


def per_set(row):
    return float(row["t_na_zbior_s"])


def series_t1(b, out, cfg):
    """D, rodzina pesymistyczna: pelny przeglad k^n kandydatow."""
    for k in (2, 3, 4, 5):
        for n in range(max(4, k), cfg["n_cap_d"] + 1):
            row = b.point("T1", "D", "pes", n, k, 1, "los", 0, r_min=1)
            out.write(row)
            if per_set(row) > cfg["tmax"]:
                break


def series_t2(b, out, cfg):
    """D, dane losowe (S podzielna przez k) w trzech porzadkach."""
    for k in (2, 3):
        for n in range(4, cfg["n_cap_d"] + 1):
            rows = [b.point("T2", "D", "los", n, k, 20, order, 2000 + n, r_min=10)
                    for order in ("los", "nier", "niem")]
            for row in rows:
                out.write(row)
            if max(per_set(r) for r in rows) > cfg["tmax"]:
                break


def series_t3(b, out, cfg):
    """A, losowe liczby 64-bitowe: zakres wymagany i duze n."""
    for k, order in ((2, "los"), (3, "los"), (10, "los"), (3, "nier")):
        for n in cfg["small_n"]:
            if n >= k:
                out.write(b.point("T3", "A", "los", n, k, 64, order, 3000 + n, r_min=20))
    for order in ("los", "nier"):
        for n in cfg["large_n"]:
            out.write(b.point("T3", "A", "los", n, 3, 64, order, 3000 + n, r_min=20))


def series_t4(b, out, cfg):
    """A, wplyw dlugosci liczb b przy stalym n."""
    for bits in (16, 32, 64, 128, 256, 512, 1024):
        out.write(b.point("T4", "A", "los", cfg["t4_n"], 3, bits, "los", 4000 + bits, r_min=5))


def series_t5(b, out, cfg):
    """A, jakosc na danych z podzialem idealnym (delta* = 0)."""
    for k in (2, 3):
        for n in (10, 20, 50, 100, 200):
            out.write(b.point("T5", "A", "idealny", n, k, 30, "los", 5000 + n,
                              r_min=cfg["t5_r"], r_max=cfg["t5_r"]))


def compare_row(n, k, bits, seed, row_a, sets_a, row_d, sets_d, count):
    """Porownuje A i D na pierwszych count zbiorach (te same dane)."""
    if len(sets_a) < count or len(sets_d) < count:
        raise ValueError("T6: za malo sprawdzonych zbiorow")
    better = zero = 0
    d_a, d_d, ratios = [], [], []
    for (tot_a, max_a, delta_a), (tot_d, max_d, delta_d) in zip(sets_a[:count], sets_d[:count]):
        if (tot_a, max_a) != (tot_d, max_d):
            raise ValueError(f"T6 n={n} k={k}: A i D dostaly rozne zbiory")
        if delta_d > delta_a:
            raise ValueError(f"T6 n={n} k={k}: D zwrocil gorszy podzial niz A")
        better += delta_a == delta_d
        zero += delta_d == 0
        d_a.append(delta_a / max_a)
        d_d.append(delta_d / max_d)
        if delta_d > 0:
            ratios.append(delta_a / delta_d)
    return {"seria": "T6", "n": n, "k": k, "bity": bits, "ziarno": seed, "zbiorow": count,
            "R_A": row_a["R"], "R_D": row_d["R"],
            "t_A_s": row_a["t_na_zbior_s"], "t_D_s": row_d["t_na_zbior_s"],
            "odsetek_A_opt": f"{better / count:.6g}", "odsetek_opt0": f"{zero / count:.6g}",
            "dA_amax_sr": f"{statistics.fmean(d_a):.6g}",
            "dD_amax_sr": f"{statistics.fmean(d_d):.6g}",
            "iloraz_med": f"{statistics.median(ratios):.6g}" if ratios else "",
            "iloraz_max": f"{max(ratios):.6g}" if ratios else ""}


def series_t6(b, out, cfg):
    """A i D na tych samych zbiorach (dane los, b=20): jakosc i czas."""
    count = cfg["t6_r"]
    for k in (2, 3, 4):
        for n in range(max(4, k), cfg["n_cap_d"] + 1):
            seed = 6000 + 100 * k + n
            # obie serie zaczynaja od tych samych `count` zbiorow (ten sam generator)
            row_a = b.point("T6", "A", "los", n, k, 20, "los", seed, r_min=count)
            sets_a = b.last_sets
            row_d = b.point("T6", "D", "los", n, k, 20, "los", seed, r_min=count)
            sets_d = b.last_sets
            out.write(compare_row(n, k, 20, seed, row_a, sets_a, row_d, sets_d, count))
            if per_set(row_d) > cfg["t6_tmax"]:
                break


SERIES = {"T1": series_t1, "T2": series_t2, "T3": series_t3, "T4": series_t4,
          "T5": series_t5, "T6": series_t6}


def cpu_name():
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                 r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        except OSError:
            pass
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "nieznany"


def gcc_version():
    try:
        out = subprocess.run(["gcc", "--version"], capture_output=True, text=True)
        return out.stdout.splitlines()[0]
    except (OSError, IndexError):
        return "nieznana (gcc niedostepny w PATH)"


def find_program(name):
    """Pierwsza istniejaca sciezka z Exe/name i name w biezacym katalogu."""
    for candidate in (Path("Exe") / (name + EXE), Path(name + EXE)):
        if candidate.is_file():
            return str(candidate)
    return None


def main():
    parser = argparse.ArgumentParser(description="Pomiary czasu programu taio.")
    parser.add_argument("--serie", nargs="+", choices=sorted(SERIES), default=sorted(SERIES))
    parser.add_argument("--pilot", action="store_true", help="szybki przebieg kontrolny")
    parser.add_argument("--tmax", type=float, default=10.0,
                        help="seria D konczy sie, gdy czas na zbior przekroczy tmax [s]")
    parser.add_argument("--taio", default=None, help="sciezka do programu taio")
    parser.add_argument("--gen", default=None,
                        help="sciezka do generatora gen; 'wbudowany' wymusza generator w Pythonie")
    parser.add_argument("--wyniki", default="wyniki")
    parser.add_argument("--robocze", default="robocze")
    parser.add_argument("--zostaw", action="store_true", help="nie usuwaj plikow roboczych")
    parser.add_argument("--generuj", nargs=8, metavar=("RODZINA", "N", "K", "R", "BITY",
                                                       "PORZADEK", "ZIARNO", "PLIK"),
                        help="tylko zapisz plik danych wbudowanym generatorem (jak gen)")
    args = parser.parse_args()

    if args.generuj:
        family, n, k, sets, bits, order, seed, path = args.generuj
        try:
            generate_file(family, int(n), int(k), int(sets), int(bits), order, int(seed), path)
        except ValueError as exc:
            parser.error(str(exc))
        return

    args.taio = args.taio or find_program("taio")
    if args.taio is None or not Path(args.taio).is_file():
        parser.error("nie znaleziono programu taio (Exe/taio" + EXE + "); podaj --taio")
    if args.gen == "wbudowany":
        args.gen = None
    elif args.gen is None:
        args.gen = find_program("gen")

    cfg = {"tmax": args.tmax, "n_cap_d": 40, "t4_n": 100_000, "t5_r": 100,
           "t6_r": 100, "t6_tmax": 0.25,
           "small_n": list(range(5, 201, 5)),
           "large_n": [500, 1_000, 2_000, 5_000, 10_000, 20_000, 50_000,
                       100_000, 200_000, 500_000, 1_000_000]}
    if args.pilot:
        cfg.update(tmax=min(args.tmax, 0.3), t4_n=5_000, t5_r=20, t6_r=20, t6_tmax=0.01,
                   small_n=[5, 50, 200], large_n=[1_000, 10_000])

    results = Path(args.wyniki)
    results.mkdir(parents=True, exist_ok=True)
    bench = Bench(args)
    print(f"taio: {bench.taio}", flush=True)
    print(f"generator: {bench.gen or 'wbudowany (Python)'}", flush=True)
    t0 = bench.measure_t0()
    print(f"T0 (start programu) = {t0 * 1000:.2f} ms", flush=True)
    env = [
        f"data: {datetime.datetime.now().isoformat(timespec='seconds')}",
        f"system: {platform.platform()}",
        f"procesor: {cpu_name()}",
        f"python: {sys.version.split()[0]}",
        f"gcc: {gcc_version()}",
        f"generator: {'gen' if bench.gen else 'wbudowany'}",
        f"T0_s: {t0:.6f}",
        f"tmax_s: {cfg['tmax']}",
        f"pilot: {args.pilot}",
        f"serie: {' '.join(args.serie)}",
    ]
    (results / "srodowisko.txt").write_text("\n".join(env) + "\n", encoding="utf-8")
    for name in args.serie:
        print(f"Seria {name}", flush=True)
        out = CsvOut(results / f"{name}.csv", COLUMNS_T6 if name == "T6" else COLUMNS)
        try:
            SERIES[name](bench, out, cfg)
        finally:
            out.close()


if __name__ == "__main__":
    main()
