- **Imported facts no longer get stuck after a bad reply.** A failed organizer call (an outage, or a reply Dom can't
  read) no longer uses up a try for every fact in its batch: the batch waits a little longer each time and is tried
  again by itself. Each retry, including **Try again**, now tells the organizer why the last try failed. After this
  update, facts stuck after three tries get one fresh try by themselves.
