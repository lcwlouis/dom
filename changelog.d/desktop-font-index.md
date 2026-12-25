- **The desktop starts faster on a Raspberry Pi.** Its browser used to read all 2,100 fonts at every start, which was
  over half of everything read from the memory card. Dom now keeps the browser's list of fonts and reuses it, which took
  about 12 seconds off a start in a test on a Pi. The first start after an update of the desktop image is still slow:
  Dom makes the list quietly after that desktop stops.
