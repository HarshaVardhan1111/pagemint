"""Readers for hiring systems with public job feeds."""

from pagemint.jobs.readers import ashby, greenhouse, lever, recruitee, workable, workday

READERS = {
    "greenhouse": greenhouse,
    "lever": lever,
    "ashby": ashby,
    "workday": workday,
    "recruitee": recruitee,
    "workable": workable,
}
