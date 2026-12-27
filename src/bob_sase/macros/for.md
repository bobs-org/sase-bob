---
name: for
description: >-
  Let a Bob task work on a bead that already exists. Write it in the task's sase block:
  #for:<bead-id>, or #for(<bead-id>, keep=true) to leave the bead open when the work is
  done. It adds nothing to the prompt.
input:
  bead:
    type: word
    description: The full ID of the task bead this Bob task is for, as in sase-lk.
  keep:
    type: bool
    default: false
    description: Leave the bead open when the run is done.
---
