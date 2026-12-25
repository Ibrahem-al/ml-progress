// POST /api/job/progress with "Authorization: Bearer <job_token>": buffer progress/metrics/events and get
// the control doc back (the retired POST /api/progress/{token} carried the credential in the path).
import { progressRoute, headerToken } from "../../lib/job.js";

export default progressRoute(headerToken);
