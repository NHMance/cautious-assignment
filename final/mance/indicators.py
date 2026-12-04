"""Configurable indicators for the final project."""

from collections import deque
from statistics import mean, stdev

from week05.copper.strategy import Indicators


class IndicatorSeries:
    def __init__(self, *, fast=9, slow=21, z_period=24, er_period=24, atr_period=14,
                 flat_z=0.0):
        self.fast, self.slow = fast, slow
        self.z_period, self.er_period, self.atr_period = z_period, er_period, atr_period
        self.flat_z = flat_z
        self.closes = deque(maxlen=max(slow, z_period, er_period))
        self.initial_tr = []
        self.atr = self.ema9 = self.ema21 = None

    def push(self, bar):
        close = bar.close
        previous = list(self.closes)
        tr = bar.high - bar.low
        if previous:
            tr = max(tr, abs(bar.high - previous[-1]), abs(bar.low - previous[-1]))
        if self.atr is None:
            self.initial_tr.append(tr)
            if len(self.initial_tr) == self.atr_period:
                self.atr = mean(self.initial_tr)
        else:
            self.atr = ((self.atr_period - 1) * self.atr + tr) / self.atr_period
        if not previous:
            self.ema9 = self.ema21 = close
        else:
            self.ema9 += (close - self.ema9) * (2 / (self.fast + 1))
            self.ema21 += (close - self.ema21) * (2 / (self.slow + 1))
        er = z = None
        if len(previous) >= self.er_period:
            closes = previous[-self.er_period:] + [close]
            travel = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
            er = abs(close - closes[0]) / travel if travel else 0.0
        if len(previous) >= self.z_period:
            sample = previous[-self.z_period:]
            deviation = stdev(sample)
            z = (close - mean(sample)) / deviation if deviation else self.flat_z
        self.closes.append(close)
        return Indicators(self.ema9 if len(self.closes) >= self.fast else None,
                          self.ema21 if len(self.closes) >= self.slow else None, self.atr, er, z)
