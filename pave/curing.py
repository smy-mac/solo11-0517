"""Exact thermal endpoints and evidence-based cure time."""
from fractions import Fraction
from .store import exact, inside, rational


def adaptation(width, base, targets, length, rule, limit):
    results = []
    for temp in targets:
        change = -rational(rule['alpha']) * length * (temp - base)
        gap = width + change
        strain = abs(change) / width
        reasons = []
        if gap <= 0:
            reasons.append('GAP_NONPOSITIVE')
        if gap < rule['width'][0]:
            reasons.append('GAP_TOO_NARROW')
        if gap > rule['width'][1]:
            reasons.append('GAP_TOO_WIDE')
        if strain > rational(limit):
            reasons.append('STRAIN_EXCEEDED')
        results.append(dict(temperature=temp, change=exact(change), width=exact(gap),
                            strain=exact(strain), reasons=reasons))
    return results, list(dict.fromkeys(code for endpoint in results for code in endpoint['reasons']))


def contribution(start, end, temperature, rule):
    return end - start if inside(temperature, rule['cure_temperature']) else 0


def volume_limits(volume):
    return Fraction(9 * volume, 10), Fraction(11 * volume, 10)
