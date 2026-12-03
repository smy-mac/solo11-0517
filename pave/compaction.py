"""Pure cooling, thickness and handover calculations."""
from fractions import Fraction
from math import ceil, floor
from .store import exact, inside, rational


def temperature(cell, rule, minute):
    unload = cell['unload']
    return unload['temperature'] - rational(rule['cooling']) * (minute - unload['minute'])


def window(cell, rule, minute):
    unload = cell['unload']
    base, t0 = unload['temperature'], unload['minute']
    lo, hi = rule['roller_temperature']
    cooling = rational(rule['cooling'])
    start = max(t0, t0 + ceil((base - hi) / cooling))
    end = t0 + floor((base - lo) / cooling) + 1
    return dict(interval=[start, end] if start < end else [],
                remaining=max(0, end - max(start, minute)))


def decision(cell, rule, minute, cores):
    thickness = Fraction(cell['unload']['mass'] * 1000, cell['area']) / rational(rule['density'])
    temp = temperature(cell, rule, minute)
    readings = [core['density'] for core in cores]
    predicted = min(10000, rule['initial'] + cell['effective_passes'] * rule['increment'])
    reasons = []
    if not inside(thickness, list(map(rational, rule['thickness']))):
        reasons.append('THICKNESS_LOW' if thickness < rational(rule['thickness'][0]) else 'THICKNESS_HIGH')
    if predicted < rule['prediction_min']:
        reasons.append('PREDICTED_DENSITY_LOW')
    if not readings:
        reasons.append('CORE_MISSING')
    elif min(readings) < rule['core_min']:
        reasons.append('CORE_DENSITY_LOW')
    if temp > rule['cool_max']:
        reasons.append('NOT_COOL')
    return dict(thickness=exact(thickness), temperature=exact(temp), predicted=predicted,
                core_densities=readings, reasons=reasons, version=cell['rule'])
