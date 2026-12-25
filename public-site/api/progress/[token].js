// POST /api/progress/{job_token}: retired. Older notebooks sent the job token in this path; their mlp.py must be
// replaced by the current one, which uses /api/job/* with the token in an Authorization header. Answers 410
// without touching storage.
import { legacyGone } from "../../lib/job.js";

export default legacyGone;
