"""Hypothetical renewable resources: weather in, hourly potential megawatts out.

`solar` and `wind` are pure numpy (sun position, tracker geometry, transposition, the PVWatts
chain, the power curve); `plant` ties them to the committed weather files and the hour-label
convention; `cli` is `python -m caiso_platform simulate`. Dollars are never computed here: the
warehouse settles generation against the day-ahead price in SQL.
"""
