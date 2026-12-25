// GET /api/job/control with "Authorization: Bearer <job_token>": desired state of one cloud job + when
// the Mac was last seen (the retired GET /api/control/{token} carried the credential in the path).
import { controlRoute, headerToken } from "../../lib/job.js";

export default controlRoute(headerToken);
