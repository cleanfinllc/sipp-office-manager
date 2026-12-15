"""The orchestrator: plan -> recipe or bounded tool loop -> policy -> record.

* ``entities``  — vendor / site / invoice-number resolution with near misses
* ``lookups``   — read-only, fixed-SQL lookups (invoice lifecycle, site CF,
                  ticket state, mailbox)
* ``registry``  — the read-only tools the open-ended mode may call
* ``recipes``   — deterministic plans for the common requests
* ``actions`` / ``policy`` — the closed action vocabulary and its gate
* ``executor``  — the only module that acts, after a person approves
* ``store``     — the orchestrator's own bookkeeping tables
* ``service``   — ``handle`` (one chat turn) and ``decide`` (approve/reject)

Same shape as the O&M case agent (``core/om_agent``): the model proposes,
policy disposes, and nothing outside the executor writes a business table.
"""
