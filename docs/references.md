# Public references and ideas used

Records Hawk is an independent implementation. No code, data or text was copied from the projects below; they are listed for design context only. Check each project's own repository for its license and current capabilities.

## Public-records software (context, not dependencies)

| Project | Link | What we took as an idea |
|---|---|---|
| MuckRock | https://github.com/MuckRock/muckrock | Requests as long-lived cases with correspondence threads; agency-specific routing matters more than generic templates. |
| Alaveteli (mySociety) | https://github.com/mysociety/alaveteli | Correspondence is evidence; unmatched replies need a human review queue. |

Differences: Records Hawk is a local, single-operator tool, not a public platform. It publishes nothing, and its jurisdiction rules are small versioned data files with citations.

## Engineering-practice references

| Reference | Link | Practical idea applied |
|---|---|---|
| gstack | https://github.com/garrytan/gstack | Claims carry their evidence: every filing, receipt and deadline points to stored bytes, a hash, or a reason trail. |
| pstack (Cursor plugins) | https://github.com/cursor/plugins/tree/main/pstack | Each jurisdiction's rules inform its filing checklist, forms and appeal route. |
| Matt Pocock's skills | https://github.com/mattpocock/skills | Handoff discipline: the case bundle (manifest, timeline, evidence) lets someone else resume a case cleanly. Fixed vocabulary (case, filing, evidence, deadline, handoff) is used consistently in code and UI. |
| karpathy/autoresearch | https://github.com/karpathy/autoresearch | One fixed objective check per change: golden date tables and the offline journey (`hawk sample`) are the acceptance metric. The unattended-loop idea is deliberately **not** used: nothing files, sends or advances legal state without the operator. |

## Official legal and procedural sources

Each jurisdiction pack in `records_hawk/packs/*.json` lists its sources, check date and version. Main entry points:

- Federal FOIA: https://www.justice.gov/oip/freedom-information-act-5-usc-552, https://www.foia.gov/how-to.html, https://www.foia.gov/agency-search.html, https://www.opm.gov/policy-data-oversight/pay-leave/federal-holidays/
- Pennsylvania RTKL: https://www.openrecords.pa.gov/RTKL/HowToFile.cfm, https://www.openrecords.pa.gov/RTKL/Forms.cfm, https://www.openrecords.pa.gov/Appeals/HowToFile.cfm
- New Jersey OPRA: https://www.nj.gov/grc/laws/act/, https://www.nj.gov/grc/public/complaints/time.html, https://www.nj.gov/grc/public/request/, https://nj.gov/grc/register/
