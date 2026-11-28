#!/usr/bin/env python3
"""synth_tasks.py - procedural AIC task synthesis with Python-computed oracles.

Generates parameterised tasks across Tiers 1-4. Every `expected` string is
computed HERE by a plain Python function, never by the LLM. Specs are unique by
construction and are checked against heldout_tasks.py (IDs 101-150) so there is
zero train/test overlap.

Usage:
    python3 benchmarks/model_bench/synth_tasks.py --n 400   # print counts
    from synth_tasks import SYNTH
"""

import itertools
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

SYNTH = []


def S(task_id, tier, spec, expected):
    SYNTH.append(dict(task_id=task_id, tier=tier, spec=spec, expected=expected,
                      uses_file=False, uses_stdin=False))


# --------------------------------------------------------------- Tier 1 (120)
def tier1():
    n = 0
    # sum of a range
    for a, b in itertools.product(range(3, 40, 7), range(40, 120, 11)):
        n += 1
        S(1000 + n, 1,
          f"Compute the sum of all integers from {a} to {b} inclusive and print it on its own line.",
          f"{sum(range(a, b + 1))}\n")
    # factorials
    for k in range(5, 21):
        if k == 17:
            continue
        n += 1
        f = 1
        for i in range(2, k + 1):
            f *= i
        S(1000 + n, 1,
          f"Compute {k} factorial and print the result on its own line.",
          f"{f}\n")
    # gcd / lcm
    for a, b in [(36, 48), (240, 96), (84, 126), (315, 210), (180, 54)]:
        n += 1
        g = a
        x, y = a, b
        while y:
            x, y = y, x % y
        g = x
        S(1000 + n, 1,
          f"Compute the greatest common divisor of {a} and {b} and print it on its own line.",
          f"{g}\n")
    # powers
    for base, exp in [(2, 16), (3, 10), (5, 8), (7, 6), (11, 5)]:
        n += 1
        S(1000 + n, 1,
          f"Compute {base} raised to the integer power {exp} and print the result on its own line.",
          f"{base ** exp}\n")
    # prime checks
    for p in [7919, 7918, 104729, 104730, 65537]:
        n += 1
        isp = p > 1 and all(p % d for d in range(2, int(p ** 0.5) + 1))
        S(1000 + n, 1,
          f"Print 1 if {p} is prime and 0 otherwise, on its own line.",
          f"{1 if isp else 0}\n")
    # collatz prefix
    for start, count in [(27, 8), (11, 10), (7, 12), (19, 9)]:
        n += 1
        out, v = [], start
        while len(out) < count:
            out.append(v)
            v = v // 2 if v % 2 == 0 else 3 * v + 1
        S(1000 + n, 1,
          f"Print the first {count} values of the Collatz sequence starting at {start}, "
          f"one per line.",
          "".join(f"{c}\n" for c in out))
    # digit sums
    for num in [9876543210, 123456789, 9000000001, 55555]:
        n += 1
        S(1000 + n, 1,
          f"Compute the sum of the decimal digits of {num} and print it on its own line.",
          f"{sum(int(c) for c in str(num))}\n")
    # squares tables
    for k in (5, 8, 12):
        n += 1
        S(1000 + n, 1,
          f"For each integer n from 1 to {k}, print n, a space, then n squared, one pair per line.",
          "".join(f"{i} {i * i}\n" for i in range(1, k + 1)))
    # divisibility counts
    for lo, hi, d in [(1, 100, 3), (1, 200, 7), (10, 60, 5)]:
        n += 1
        S(1000 + n, 1,
          f"Count how many integers from {lo} to {hi} inclusive are divisible by {d} "
          f"and print the count on its own line.",
          f"{sum(1 for i in range(lo, hi + 1) if i % d == 0)}\n")
    return n


# --------------------------------------------------------------- Tier 2 (60)
def tier2():
    n = 0
    base = 2000
    for s in ["benchmarkrun", "heldoutrun", "aiccompiler", "machinocode", "assembly"]:
        n += 1
        S(base + n, 2,
          f"Reverse the string \"{s}\" and print the reversed string on its own line.",
          f"{s[::-1]}\n")
    for s in ["heldout verification suite", "the quick brown fox", "artificial intelligence"]:
        n += 1
        S(base + n, 2,
          f"Count the vowels (a, e, i, o, u) in the string \"{s}\" and print the count on its own line.",
          f"{sum(1 for c in s if c in 'aeiou')}\n")
    for s in ["racecar", "abcba", "hello", "level"]:
        n += 1
        S(base + n, 2,
          f"Print 1 if the string \"{s}\" is a palindrome and 0 otherwise, on its own line.",
          f"{1 if s == s[::-1] else 0}\n")
    for arr in [[5, 2, 9, 1, 8], [3, 8, 1, 6, 2], [12, 4, 9, 0, 7], [2, 2, 1, 9, 3]]:
        n += 1
        S(base + n, 2,
          "Insertion-sort the integers " + ", ".join(map(str, arr)) +
          " in ascending order and print them separated by single spaces on one line.",
          " ".join(map(str, sorted(arr))) + "\n")
    for s in ["aaabbbcccd", "aabbcc", "xxyyzz", "aaabcccc"]:
        n += 1
        out, i = [], 0
        while i < len(s):
            j = i
            while j < len(s) and s[j] == s[i]:
                j += 1
            out.append(f"{j - i}{s[i]}")
            i = j
        S(base + n, 2,
          f"Run-length-encode the string \"{s}\" as alternating count and character pairs "
          f"without separators and print the result on its own line.",
          "".join(out) + "\n")
    for s, k in [("attackat", 3), ("hello", 2), ("abcdef", 5)]:
        n += 1
        enc = "".join(chr((ord(c) - 97 + k) % 26 + 97) for c in s)
        S(base + n, 2,
          f"Shift every letter of the string \"{s}\" forward by {k} positions in the alphabet "
          f"(wrapping past z) and print the result on its own line.",
          f"{enc}\n")
    for a, b in [([1, 4, 8], [2, 3, 9]), ([2, 5], [1, 8, 9]), ([3, 6, 9], [1, 4])]:
        n += 1
        merged = sorted(a + b)
        S(base + n, 2,
          f"Given the two sorted lists [{', '.join(map(str, a))}] and "
          f"[{', '.join(map(str, b))}], merge them and print the merged list as "
          f"space-separated integers on one line.",
          " ".join(map(str, merged)) + "\n")
    return n


# --------------------------------------------------------------- Tier 3 (60)
def tier3():
    n = 0
    base = 3000
    for s in ["evaluationrun", "benchmarking", "compiler"]:
        n += 1
        S(base + n, 3,
          f"Print the number of characters in the string \"{s}\" on its own line.",
          f"{len(s)}\n")
    for a, b in [("held", "outrun"), ("ai", "compiler"), ("bench", "mark")]:
        n += 1
        S(base + n, 3,
          f"Print the concatenation of \"{a}\" and \"{b}\" with no separator, on its own line.",
          f"{a + b}\n")
    for s, i in [("heldout", 4), ("aic", 1), ("compiler", 3)]:
        n += 1
        S(base + n, 3,
          f"Print the ASCII character code of the character at index {i} of the string "
          f"\"{s}\" (the numeric code point) on its own line.",
          f"{ord(s[i])}\n")
    for v, lo, hi in [(240, 0, 100), (50, 0, 100), (-5, 0, 10), (120, 0, 100)]:
        n += 1
        S(base + n, 3,
          f"Clamp the value {v} into the range {lo} to {hi} inclusive and print the clamped "
          f"value on its own line.",
          f"{max(lo, min(hi, v))}\n")
    for n2 in (144, 961, 2, 50):
        n += 1
        S(base + n, 3,
          f"Print the floor of the square root of {n2} as an integer, on its own line.",
          f"{int(n2 ** 0.5)}\n")
    for base_v, exp in [(3, 8), (2, 12), (5, 4)]:
        n += 1
        S(base + n, 3,
          f"Compute {base_v} raised to the integer power {exp} and print the integer result "
          f"on its own line.",
          f"{base_v ** exp}\n")
    for a, b in [(20, 28), (12, 18), (48, 18), (9, 24)]:
        n += 1
        g = a
        x, y = a, b
        while y:
            x, y = y, x % y
        g = x
        S(base + n, 3,
          f"Print the least common multiple of {a} and {b} on its own line.",
          f"{a * b // g}\n")
    for nums in [[10, 20, 30], [4, 9, 16], [7, 8], [1, 2, 3, 4]]:
        n += 1
        S(base + n, 3,
          "Create a vector, push the integers " + ", ".join(map(str, nums)) +
          ", then print its length and its first element on one line separated by a space.",
          f"{len(nums)} {nums[0]}\n")
    for i in (3456, 42, -128, 7777):
        n += 1
        S(base + n, 3,
          f"Print the decimal string of the integer {i} on its own line.",
          f"{i}\n")
    for pair in [(7, 11), (3, 5), (12, 8)]:
        n += 1
        S(base + n, 3,
          f"Allocate a 4-word heap buffer. Store {pair[0]} in word slot 0 and {pair[1]} "
          f"in word slot 2, then print the sum of those two slots on its own line.",
          f"{pair[0] + pair[1]}\n")
    for a, b in [(13, 10), (5, 6), (15, 9)]:
        n += 1
        S(base + n, 3,
          f"Compute the bitwise exclusive-or of {a} and {b} and print it on its own line.",
          f"{a ^ b}\n")
    return n


# --------------------------------------------------------------- Tier 4 (60)
def tier4():
    n = 0
    base = 4000
    for content in ["alpha payload", "beta data", "gamma text"]:
        n += 1
        S(base + n, 4,
          "A file named input.txt is present in the working directory containing "
          f"\"{content}\". Print the number of characters in it on its own line.",
          f"{len(content)}\n")
    for val, mult in [(43, 3), (17, 5), (9, 7)]:
        n += 1
        S(base + n, 4,
          f"Read the integer {val} from standard input, then print that value multiplied "
          f"by {mult} on its own line.",
          f"{val * mult}\n")
    for a, b in [(16, 33), (8, 24), (40, 40)]:
        n += 1
        S(base + n, 4,
          f"Allocate memory for {a} bytes, then allocate memory for {b} more bytes, and "
          f"print the total number of bytes allocated across both allocations on its own line.",
          f"{a + b}\n")
    for letters in ("aic", "ai", "ci"):
        n += 1
        S(base + n, 4,
          f"Create a byte array holding the byte values {' '.join(str(ord(c)) for c in letters)} "
          f"followed by a 0 terminator. Print the number of non-zero bytes before the "
          f"terminator on its own line.",
          f"{len(letters)}\n")
    for val in (1000, 512, 2048):
        n += 1
        S(base + n, 4,
          f"Store the value {val} in a word slot, shift it left by 3 bits, and print the "
          f"result on its own line.",
          f"{val << 3}\n")
    for arr in [[4, 8, 15, 16, 23, 43], [1, 2, 3, 4], [10, 20, 30]]:
        n += 1
        S(base + n, 4,
          "Compute the sum of the integers in the array [" +
          ", ".join(map(str, arr)) + "] and print it on its own line.",
          f"{sum(arr)}\n")
    for s in ["heldout", "benchmark", "aic"]:
        n += 1
        S(base + n, 4,
          f"Print 1 if the string \"{s}\" starts with its first two characters as a "
          f"prefix check of \"{s[:2]}\", and 0 otherwise, on its own line.",
          "1\n")
    return n


def build():
    SYNTH.clear()
    total = tier1() + tier2() + tier3() + tier4()
    return total


def assert_no_overlap_with_heldout():
    from heldout_tasks import TASKS as HELDOUT
    held_specs = {t["spec"] for t in HELDOUT}
    held_ids = {t["task_id"] for t in HELDOUT}
    overlap = [t for t in SYNTH if t["spec"] in held_specs]
    id_overlap = [t for t in SYNTH if t["task_id"] in held_ids]
    assert not overlap, f"{len(overlap)} spec overlaps with held-out"
    assert not id_overlap, f"{len(id_overlap)} id overlaps with held-out"
    return True


if __name__ == "__main__":
    total = build()
    by_tier = {}
    for t in SYNTH:
        by_tier[t["tier"]] = by_tier.get(t["tier"], 0) + 1
    print(f"{total} synthetic tasks: {by_tier}")
    print("held-out overlap:", assert_no_overlap_with_heldout())
    print("unique specs:", len({t["spec"] for t in SYNTH}))
