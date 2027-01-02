- **No more garbled video notes from a wrong face crop.** The studio's video worker now finds faces with a detector
  that ships with it and never quietly swaps in a weaker one: it checks itself as it starts, uses the outfit's portrait
  for a still with no face, and drops a clip that lost the face instead of sending it. Update the studio host by running
  `scripts/prepare-workers.sh` again and restarting the studio.
