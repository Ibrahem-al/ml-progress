// The constants of core.py, and the instance's paths (set in main.cpp / conf.cpp before anything else runs).
#pragma once
#include <string>
struct Conf {                       // the paths and switches at the head of core.py
  std::string home, base, data, log_dir, run_dir, db_path;
  int port = 7777;
  bool isolated = false, allow_keychain = true, allow_kaggle = true, allow_fanwatch = true;
  bool test = false;                // MLP_TEST=1 on an isolated instance: enables POST /_test
};
extern Conf conf;
inline constexpr const char* VERSION = "1.2.0";
inline const char* const LOCAL_SETTINGS[] = {"cpu_cap_pct", "fan_limit", "fan_max_rpm", "gpu_cap_pct", "mac_gpu_slots", "max_cpu_cores", "max_mac_jobs", "max_ram_gb", "publish_unmarked", "throttle_agent_children", "throttle_agent_duty"};
inline const char* const JOB_STATES[] = {"finished", "needs_relaunch", "paused", "pausing", "resuming", "running"};
inline const char* const PAUSE_REASONS[] = {"guard", "heat", "quota", "sleep", "user"};
inline const char* const SOURCES[] = {"claude", "research", "user"};
inline constexpr long long CKPT_MAX_AGE_S = 900;
inline constexpr long long HEARTBEAT_TIMEOUT_S = 120;
inline constexpr long long GUARD_GRACE_S = 45;
inline constexpr long long GUARD_TERM_GRACE_S = 60;
inline constexpr long long GUARD_KILL_WAIT_S = 10;
inline constexpr double PID_START_TOLERANCE_S = 0.001;
inline constexpr const char* COOP_ONLY = "its process wasn't started by the coordinator or by mlp.py";
inline constexpr const char* WAITING = "waiting for resources";
inline constexpr long long JOB_ALIVE_S = 120;
inline constexpr long long SILENT_S = 600;
inline constexpr long long DRAIN_FRESH_S = 300;
inline constexpr long long KAGGLE_FIRST_REPORT_S = 1800;
inline constexpr const char* CONFIRM_STOPPED = "confirm the old run has stopped";
inline constexpr const char* NO_CHECKPOINT = "no checkpoint found; press Resume to start fresh";
inline constexpr const char* OLDER_CHECKPOINT = "resumed from an older checkpoint (step %d of %d, about %d min lost); press Resume to continue from it";
inline constexpr const char* DETACHED = "detached: its process now runs";
inline constexpr const char* DETACHED_REASON = "detached: its process now runs another job";
inline constexpr const char* OLD_RUNNING = "the old process is still running";
inline constexpr const char* DECLARE = "declare its resources: POST /leases for this job first";
inline constexpr long long LINGER_FLAG_S = 30;
inline constexpr long long MAX_CWD = 1000;
inline constexpr size_t KAGGLE_META_MAX = 1 << 20;    // of a kernel-metadata.json
inline constexpr long long QUARANTINE_KEEP_DAYS = 30;
inline constexpr long long COOP_QUIET_S = 600;
inline constexpr long long STALE_EXPIRE_S = 86400;
inline constexpr long long RELAY_SEQ_RESET_S = 60;
inline constexpr long long RESUME_LOSS_S = 900;
inline constexpr long long OUTBOX_KEEP_DAYS = 14;
inline constexpr long long LEASE_KEEP_DAYS = 30;
inline constexpr long long FLAG_KEEP_DAYS = 90;
inline constexpr long long FLAG_COOLDOWN_MAX_S = 3600;
inline constexpr long long HOUSEKEEPING_EVERY_S = 3600;
inline constexpr long long HEAT_OVER_S = 6;
inline constexpr long long HEAT_STEP_S = 12;
inline constexpr long long HEAT_COOL_STEP_S = 30;
inline constexpr long long HEAT_MARGIN_RPM = 300;
inline constexpr long long HEAT_MIN_MARGIN_RPM = 150;
inline constexpr long long HEAT_LIMIT_OVER_MIN_RPM = 300;
inline constexpr long long HEAT_ATLIMIT_S = 60;
inline constexpr long long HEAT_PAUSE_S = 60;
inline constexpr long long HEAT_RESUME_S = 120;
inline constexpr long long HEAT_STALE_S = 30;
inline constexpr long long HEAT_NODATA_S = 1800;
inline constexpr double HEAT_SLICE_S = 2.0;
inline constexpr double CPU_DUTY_FLOOR = 0.2;
inline constexpr double CPU_RECOVER_STEP = 0.1;
inline constexpr double CPU_RECOVER_S = 5.0;
inline constexpr double GPU_SAMPLE_TTL_S = 5.0;
inline constexpr double GPU_WINDOW_S = 4.0;
inline constexpr double TIER3_DUTY_FLOOR = 0.5;
inline constexpr double TIER3_HOT_CPU_PCT = 200.0;
inline constexpr double TIER3_HOT_HOLD_S = 30.0;
inline constexpr double TIER3_BG_CPU_PCT = 15.0;
inline constexpr long long PAUSING_FREEZE_S = 90;
inline constexpr long long STOP_TERM_GRACE_S = 30;
inline constexpr double DESC_SCAN_S = 5.0;
inline constexpr const char* TASKPOLICY = "/usr/sbin/taskpolicy";
inline constexpr const char* ONE_AT_A_TIME = "one Mac job at a time (your setting)";
inline const char* const METRIC_RULES[] = {"loss_spike", "nan", "stalled"};
inline const char* const SECRET_KEYS[] = {"access_key", "access_token", "api-key", "api_key", "apikey", "auth", "auth_token", "authorization", "bearer", "client_secret", "cookie", "credentials", "id_token", "key", "passphrase", "passwd", "password", "private_key", "proxy-authorization", "refresh_token", "secret", "secret_key", "session", "set-cookie", "token", "x-api-key", "x-auth-token"};
inline const char* const AGENT_HARNESS_NAMES[] = {"antigravity", "claude", "claude-code", "codex", "gemini"};
inline const char* const TIER3_EXCLUDE_BINS[] = {"bash", "brew", "cmd", "conhost", "fish", "git", "launchctl", "login", "npm", "openconsole", "pip", "pip3", "pnpm", "powershell", "pwsh", "scp", "screen", "sh",
                                                   "sqlite3", "ssh", "sudo", "systemctl", "taskpolicy", "tmux", "uv", "windowsterminal", "winget", "wsl", "yarn", "zsh"};
inline const char* const TIER3_SERVER_HINTS[] = {"clangd", "eslint_d", "gopls", "language-server", "lsp", "mcp", "pyright", "rust-analyzer", "solargraph", "typescript-language-server"};
inline const char* const INTERACTIVE_SHELLS[] = {"bash", "csh", "fish", "login", "sh", "tcsh", "zsh"};
inline const char* const BASELINE_TEXT[] = {"authors", "metric", "note", "run", "setup", "source_url", "title"};
// lifecycle.py
namespace lifecycle {
inline constexpr double ARCHIVE_IDLE_S = 86400;
inline constexpr double ARCHIVE_IDLE_LIVE_OWNER_S = 259200;
inline constexpr double ARCHIVE_SETTLE_S = 180;
inline constexpr double ARCHIVE_EVERY_S = 60;
inline constexpr double REGISTRATION_IDLE_S = 900;
inline constexpr double COMMAND_IDLE_S = 3600;
inline constexpr double CONNECTED_COMMAND_IDLE_S = 21600;
inline constexpr double RESTORE_GRACE_S = 604800;
inline constexpr double ARCHIVE_LISTEN_S = 604800;
inline constexpr double ARCHIVE_MAX_PER_SWEEP = 1000;
}
template <size_t N> inline bool in_set(const char* const (&a)[N], const std::string& s) { for (auto x : a) if (s == x) return true; return false; }
