// Dev fixture for ?mock=1. Shape follows API.md "State shape". Never sent anywhere.

function curve(n, f, step = 500, noise = 0, seed = 1) {
  let x = seed;
  const rnd = () => { x = (x * 9301 + 49297) % 233280; return x / 233280 - 0.5; };
  return Array.from({ length: n }, (_, i) => [i * step, +(f(i / (n - 1)) + rnd() * noise).toFixed(4)]);
}

// `platform` words the made-up server messages as that system's coordinator would, and gives fans to macOS only.
export function makeMockState(platform = 'macos') {
  const box = { windows: 'PC', linux: 'computer' }[platform] || 'Mac';
  const Box = box === 'computer' ? 'Computer' : box;
  const T = Date.now() / 1000;
  const m = (min) => T - min * 60;

  const metrics = {};
  const put = (run, name, tab_id, points, source = 'claude') => {
    const vals = points.map((p) => p[1]);
    metrics[`${run}|${name}`] = { run, name, tab_id, source, points, last: vals[vals.length - 1], best: name.includes('loss') ? Math.min(...vals) : Math.max(...vals) };
  };
  // the curves include the best evaluations the sessions report elsewhere (71.8 for v3 at step 22,000, 68.1 for v2
  // at step 26,000), so the chart, the comparison, Versions and History all read the same best value
  const at = (pts, step, v) => pts.map((p) => (p[0] === step ? [p[0], v] : p));
  put('distill-v3', 'val_acc', 't_1', at(curve(48, (t) => 30 + 41.8 * (1 - Math.exp(-4 * t)), 500, 1.2, 3), 22000, 71.8));
  put('distill-v2', 'val_acc', 't_1', at(curve(60, (t) => 28 + 40.1 * (1 - Math.exp(-3.5 * t)), 500, 1.0, 7), 26000, 68.1));
  put('distill-v3', 'train_loss', 't_1', curve(48, (t) => 0.55 + 3.4 * Math.exp(-5 * t), 500, 0.08, 5));
  put('distill-v3', 'teacher_loss', 't_1', curve(48, () => 0.62, 500, 0.02, 9));
  put('lora-r16', 'eval_loss', 't_2', curve(30, (t) => 0.92 + 0.9 * Math.exp(-3 * t), 100, 0.03, 11));
  put('lora-r8', 'eval_loss', 't_2', curve(30, (t) => 1.0 + 0.85 * Math.exp(-2.6 * t), 100, 0.03, 13));
  put('lora-r16', 'train_loss', 't_2', curve(30, (t) => 0.8 + 1.1 * Math.exp(-3.4 * t), 100, 0.05, 17));

  const sessions = [
    { id: 's_a1b2c3', name: 'vision-distill', task: 'Distil a ViT-B teacher into a small CNN for CIFAR-100', priority: 1, status: 'active', last_heartbeat: T - 8, created_at: m(310), holding: `${Box} 6 cores + Colab T4`, leases: ['l_1', 'l_2'], jobs: ['j_1', 'j_2', 'j_5'], tab_ids: ['t_1'], cwd: '~/projects/distill' },
    { id: 's_d4e5f6', name: 'tiny-lm-lora', task: 'LoRA fine-tune a 0.5B language model on grade-school maths', priority: 2, status: 'active', last_heartbeat: T - 21, created_at: m(190), holding: 'Kaggle P100', leases: ['l_3', 'l_4'], jobs: ['j_3', 'j_4', 'j_6'], tab_ids: ['t_2'], cwd: '~/projects/lora' },
    { id: 's_g7h8i9', name: 'data-cleanup', task: 'Deduplicate the scraped image set', priority: 3, status: 'stale', last_heartbeat: m(4), created_at: m(95), holding: '', leases: ['l_5'], jobs: ['j_7', 'j_9'], tab_ids: [] },
    { id: 's_j0k1l2', name: 'tokenizer-test', task: 'Compare two tokenizers on code', priority: 2, status: 'ended', last_heartbeat: m(600), created_at: m(900), holding: '', leases: [], jobs: [], tab_ids: [] },
  ];

  const jobs = [
    { id: 'j_1', session_id: 's_a1b2c3', tab_id: 't_1', backend: 'mac', label: 'distill-v3 student (resnet8x4)', state: 'running', reason: null, end_reason: null, needs_mac: true, step: 23500, total_steps: 40000, epoch: 47, progress: 0.5875, last_checkpoint_at: m(6), last_progress_at: T - 3, compute_s: 7400, vram_pct: 61, stop_after_epoch: false, cancel_requested: false, created_at: m(140), updated_at: T - 3, throttle: 2 },
    { id: 'j_2', session_id: 's_a1b2c3', tab_id: 't_1', backend: 'colab', label: 'teacher logits cache (ViT-B)', state: 'needs_relaunch', reason: 'quota', end_reason: null, needs_mac: false, step: 812, total_steps: 1563, epoch: null, progress: 0.52, last_checkpoint_at: m(41), last_progress_at: m(40), compute_s: 5100, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(200), updated_at: m(40) },
    { id: 'j_3', session_id: 's_d4e5f6', tab_id: 't_2', backend: 'kaggle', label: 'lora-r16 on GSM8K', state: 'running', reason: null, end_reason: null, needs_mac: false, step: 2900, total_steps: 7473, epoch: 1, progress: 0.388, last_checkpoint_at: m(19), last_progress_at: T - 5, compute_s: 6200, vram_pct: 74, stop_after_epoch: true, stop_after_save: true, cancel_requested: false, created_at: m(120), updated_at: T - 5 },
    { id: 'j_4', session_id: 's_d4e5f6', tab_id: 't_2', backend: 'mac', label: 'eval harness (greedy, 8-shot)', state: 'paused', reason: 'user', end_reason: null, needs_mac: true, step: 410, total_steps: 1319, epoch: null, progress: 0.31, last_checkpoint_at: m(25), last_progress_at: m(25), compute_s: 900, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(60), updated_at: m(25) },
    { id: 'j_5', session_id: 's_a1b2c3', tab_id: 't_1', backend: 'mac', label: 'distill-v2 student', state: 'finished', reason: null, end_reason: 'done', needs_mac: true, step: 30000, total_steps: 30000, epoch: 60, progress: 1, last_checkpoint_at: m(150), last_progress_at: m(150), compute_s: 11800, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(300), updated_at: m(150) },
    { id: 'j_6', session_id: 's_d4e5f6', tab_id: 't_2', backend: 'colab', label: 'lora-r8 on GSM8K', state: 'paused', reason: 'sleep', end_reason: null, needs_mac: false, step: 2100, total_steps: 7473, epoch: 0, progress: 0.281, last_checkpoint_at: m(52), last_progress_at: m(52), compute_s: 4300, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(110), updated_at: m(50) },
    { id: 'j_7', session_id: 's_g7h8i9', tab_id: null, backend: 'mac', label: 'perceptual-hash dedup', state: 'paused', reason: 'guard', end_reason: null, needs_mac: true, step: 51000, total_steps: 120000, epoch: null, progress: 0.425, last_checkpoint_at: m(9), last_progress_at: m(9), compute_s: 1500, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(90), updated_at: m(9) },
    { id: 'j_9', session_id: 's_g7h8i9', tab_id: null, backend: 'mac', label: 'CLIP embeddings for dedup', state: 'paused', reason: 'heat', end_reason: null, needs_mac: true, step: 1800, total_steps: 9000, epoch: null, progress: 0.2, last_checkpoint_at: m(4), last_progress_at: m(4), compute_s: 700, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(30), updated_at: m(4), throttle: 0 },
    // history (2 finished, 1 cancelled, 1 crashed then failed)
    { id: 'j_h1', session_id: 's_a1b2c3', tab_id: 't_1', backend: 'colab', label: 'teacher logits warm-up (ViT-B)', state: 'finished', reason: null, end_reason: 'done', needs_mac: false, step: 400, total_steps: 400, epoch: null, progress: 1, last_checkpoint_at: m(260), last_progress_at: m(260), compute_s: 2400, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(300), updated_at: m(260) },
    { id: 'j_h2', session_id: 's_d4e5f6', tab_id: 't_2', backend: 'kaggle', label: 'lora-r4 on GSM8K', state: 'finished', reason: null, end_reason: 'done', needs_mac: false, step: 7473, total_steps: 7473, epoch: 1, progress: 1, last_checkpoint_at: m(170), last_progress_at: m(170), compute_s: 5400, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(185), updated_at: m(170) },
    { id: 'j_h3', session_id: 's_g7h8i9', tab_id: null, backend: 'mac', label: 'near-duplicate scan (pHash v1)', state: 'finished', reason: 'cancelled by you', end_reason: 'cancelled', needs_mac: true, step: 8000, total_steps: 120000, epoch: null, progress: 0.067, last_checkpoint_at: m(100), last_progress_at: m(100), compute_s: 600, vram_pct: null, stop_after_epoch: false, cancel_requested: true, created_at: m(115), updated_at: m(99) },
    { id: 'j_h4', session_id: 's_a1b2c3', tab_id: 't_1', backend: 'mac', label: 'distill-v1 student', state: 'finished', reason: 'process exited with code 137 (out of memory)', end_reason: 'failed', needs_mac: true, step: 9100, total_steps: 30000, epoch: 18, progress: 0.303, last_checkpoint_at: m(330), last_progress_at: m(325), compute_s: 4100, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(420), updated_at: m(320) },
    { id: 'j_8', session_id: 's_j0k1l2', tab_id: null, backend: 'mac', label: 'tokenizer benchmark', state: 'finished', reason: null, end_reason: 'failed', needs_mac: true, step: 120, total_steps: 500, epoch: null, progress: 0.24, last_checkpoint_at: m(610), last_progress_at: m(605), compute_s: 300, vram_pct: null, stop_after_epoch: false, cancel_requested: false, created_at: m(700), updated_at: m(605) },
  ];

  jobs[0].explanation = 'Train a smaller image classifier to see how much accuracy it can keep on a phone.';
  jobs[2].explanation = 'Check whether a larger adapter helps a small language model solve word problems.';
  jobs.push({id:'j_wait',session_id:'s_d4e5f6',tab_id:'t_2',backend:'mac',state:'running',
    label:'Compare model outputs',explanation:'Check which questions the updated model can now solve.',
    created_at:m(3),updated_at:m(3),step:0});
  const mockArchive = [{...jobs[1], id:'j_old',label:'Old validation run',archived_at:m(1460),
    archive_reason:'The session ended three days ago and its process is gone.'}];
  const samples = Array.from({length:55},(_,i)=>[T-2*(54-i), 58+Math.sin(i/3)*14+Math.cos(i*3)*6,
    69+Math.sin(i*.8)*6, 59+i/15+Math.cos(i/5), 3720+Math.sin(i/8)*320]);
  const leases = [
    {id:'l_wait',session_id:'s_d4e5f6',job_id:'j_wait',backend:'mac',cpu_cores:2,ram_gb:6,
      est_minutes:10,status:'queued',reason:'waiting for CPU cores (7 of 8 in use)',created_at:m(3),position:3},
    { id: 'l_1', session_id: 's_a1b2c3', job_id: 'j_1', backend: 'mac', cpu_cores: 6, ram_gb: 12, gpu: true, vram_gb: 8, est_minutes: 150, status: 'granted', reason: '', created_at: m(141), granted_at: m(140) },
    { id: 'l_2', session_id: 's_a1b2c3', job_id: 'j_2', backend: 'colab', cpu_cores: 2, ram_gb: 12, gpu: true, vram_gb: 15, est_minutes: 90, status: 'granted', reason: '', created_at: m(201), granted_at: m(200) },
    { id: 'l_3', session_id: 's_d4e5f6', job_id: 'j_3', backend: 'kaggle', cpu_cores: 4, ram_gb: 16, gpu: true, vram_gb: 16, est_minutes: 240, status: 'granted', reason: '', created_at: m(121), granted_at: m(120) },
    { id: 'l_4', session_id: 's_d4e5f6', job_id: 'j_4', backend: 'mac', cpu_cores: 4, ram_gb: 10, gpu: false, vram_gb: 0, est_minutes: 40, status: 'queued', reason: `one ${box} job at a time (your setting)`, created_at: m(24), granted_at: null, position: 1 },
    { id: 'l_5', session_id: 's_g7h8i9', job_id: 'j_7', backend: 'mac', cpu_cores: 2, ram_gb: 6, gpu: false, vram_gb: 0, est_minutes: 30, status: 'queued', reason: 'guard is watching swap', created_at: m(9), granted_at: null, position: 2 },
  ];

  const tabs = [
    {
      id: 't_1', session_id: 's_a1b2c3', title: 'Distilling ViT into a small CNN', source: 'claude', created_at: m(300), updated_at: m(3),
      idea: { idea: 'Train a small CNN (1.2M parameters) to copy the answers of a big vision transformer instead of learning from labels alone.', why: 'A small model that runs fast on a phone but keeps most of the big model\'s accuracy.', success: 'At least 73% top-1 accuracy on CIFAR-100 with under 2M parameters.', source: 'claude' },
      plan: [
        { step: 'Cache the teacher\'s predictions on the training set', state: 'done', note: 'ViT-B/16, 1.2 GB of logits' },
        { step: 'Baseline student trained on labels only', state: 'done', note: '64.1% top-1' },
        { step: 'Distillation v2 (temperature 4)', state: 'done', note: '68.1% top-1' },
        { step: 'Distillation v3 (temperature 4 + feature loss)', state: 'running', note: '' },
        { step: 'Try a cosine LR schedule', state: 'skipped', note: 'v3 already uses warm-up + cosine; would duplicate work' },
        { step: 'Write up results and compare with CRD paper', state: 'next', note: '' },
      ],
      health: [
        { metric: 'Validation accuracy', now: 71.8, expected: '70–74 at epoch 47', verdict: 'normal', why: 'On track with the v2 curve, about 3 points ahead.', checked_at: m(4) },
        { metric: 'Train-vs-validation gap', now: 9.1, expected: 'under 8 points', verdict: 'watch', why: 'Slight overfitting. Fine for now; will check again at epoch 60.', checked_at: m(4) },
        { metric: 'Gradient norm', now: 41.2, expected: '1–5', verdict: 'unusual', why: 'One spike at step 23,100. Loss recovered, but it could mean the learning rate is too high.', checked_at: m(4) },
        { metric: 'Images per second', now: 1840, expected: 'paper used 8 GPUs', verdict: 'not_comparable', why: 'Different hardware, so speed can\'t be compared.', checked_at: m(30) },
      ],
      health_checked_at: m(4),
      recap: [
        { msg: 'v3 passed v2\'s best accuracy (68.1%) at epoch 31 and is now at 71.8%.', source: 'claude', created_at: m(12) },
        { msg: 'Colab ran out of free GPU time; the teacher cache job waits for a relaunch.', source: 'claude', created_at: m(40) },
        { msg: 'Asked to prioritise this over the LoRA run.', source: 'user', created_at: m(95) },
      ],
      decisions: [
        { id: 'd_1', what: 'Use temperature 4 for distillation', why: 'Standard value in the CRD paper; 2 and 8 were both worse in a quick 5-epoch test.', source: 'claude', created_at: m(250) },
        { id: 'd_2', what: 'Report CRD numbers as reference, not as a re-run', why: 'Re-running their code would take ~20 GPU hours we don\'t have.', source: 'research', created_at: m(220) },
        { id: 'd_3', what: 'This tab gets priority 1', why: 'I want the result for a talk on Monday.', source: 'user', created_at: m(95) },
      ],
      facts: [
        { label: 'Dataset', value: 'CIFAR-100 (50k train / 10k test)', source: 'claude' },
        { label: 'Teacher', value: 'ViT-B/16, 86M params', source: 'research' },
        { label: 'Student', value: 'resnet8x4, 1.2M params', source: 'claude' },
        { label: 'Deadline', value: 'Monday', source: 'user' },
      ],
      baselines: [
        { id: 'b_1', tab_id: 't_1', metric: 'top-1 accuracy (%)', value: 71.8, source: 'claude', run: 'distill-v3', setup: 'resnet8x4, 240 epochs planned', note: 'still training', created_at: m(4) },
        { id: 'b_2', tab_id: 't_1', metric: 'top-1 accuracy (%)', value: 68.1, source: 'claude', run: 'distill-v2', setup: 'resnet8x4, 60 epochs', note: '', created_at: m(150) },
        { id: 'b_3', tab_id: 't_1', metric: 'top-1 accuracy (%)', value: 75.5, source: 'research', source_url: 'https://arxiv.org/abs/1910.10699', title: 'Contrastive Representation Distillation', authors: 'Tian, Krishnan, Isola', year: 2019, comparable: true, setup: 'resnet32x4 → resnet8x4, 240 epochs', note: 'CRD method' },
        { id: 'b_4', tab_id: 't_1', metric: 'top-1 accuracy (%)', value: 73.3, source: 'research', source_url: 'https://arxiv.org/abs/1910.10699', title: 'Contrastive Representation Distillation (KD row)', authors: 'Tian, Krishnan, Isola', year: 2019, comparable: true, setup: 'same as above, plain KD', note: 'Hinton-style KD' },
        { id: 'b_5', tab_id: 't_1', metric: 'top-1 accuracy (%)', value: 81.8, source: 'research', source_url: 'https://arxiv.org/abs/2012.12877', title: 'Training data-efficient image transformers', authors: 'Touvron et al.', year: 2021, comparable: false, setup: 'transformer student, ImageNet pre-training', note: 'much bigger student' },
      ],
    },
    {
      id: 't_2', session_id: 's_d4e5f6', title: 'LoRA on grade-school maths', source: 'claude', created_at: m(185), updated_at: m(2),
      idea: { idea: 'Fine-tune only small adapter matrices (LoRA) of a 0.5B model on GSM8K word problems.', why: 'Cheap enough for free Kaggle GPUs; shows how much a tiny model can learn.', success: '+10 points over the base model on GSM8K test.', source: 'claude' },
      plan: [
        { step: 'Measure the base model on GSM8K', state: 'done', note: '28.4%' },
        { step: 'LoRA rank 8 vs rank 16', state: 'running', note: 'both on cloud GPUs' },
        { step: 'Full fine-tune for comparison', state: 'skipped', note: 'Does not fit in 16 GB VRAM' },
        { step: 'Evaluate best adapter, 8-shot', state: 'next', note: '' },
      ],
      health: [
        { metric: 'Eval loss', now: 0.97, expected: '0.9–1.1', verdict: 'normal', why: 'Falling steadily.', checked_at: m(6) },
        { metric: 'GSM8K accuracy (partial)', now: 38.2, expected: '35–45', verdict: 'normal', why: 'On the first 400 test questions.', checked_at: m(26) },
      ],
      health_checked_at: m(6),
      recap: [
        { msg: 'Rank 16 is ahead of rank 8 on eval loss (0.97 vs 1.04).', source: 'claude', created_at: m(8) },
        { msg: `The rank-8 run paused when the ${box} slept; it resumes when the ${box} wakes.`, source: 'claude', created_at: m(50) },
      ],
      decisions: [
        { id: 'd_4', what: 'Stop rank 16 after its next save', why: 'Loss has flattened; save Kaggle quota for evaluation.', source: 'claude', created_at: m(5) },
      ],
      facts: [
        { label: 'Base model', value: '0.5B parameters', source: 'claude' },
        { label: 'Dataset', value: 'GSM8K, 7,473 train problems', source: 'research' },
      ],
      baselines: [
        { id: 'b_6', tab_id: 't_2', metric: 'GSM8K accuracy (%)', value: 38.2, source: 'claude', run: 'lora-r16', setup: 'partial: 400 questions', note: '' },
        { id: 'b_7', tab_id: 't_2', metric: 'GSM8K accuracy (%)', value: 28.4, source: 'claude', run: 'base', setup: 'full test set', note: 'no fine-tuning' },
        { id: 'b_8', tab_id: 't_2', metric: 'GSM8K accuracy (%)', value: 58.5, source: 'research', source_url: 'https://arxiv.org/abs/2407.10671', title: 'Qwen2 Technical Report', authors: 'Qwen Team', year: 2024, comparable: false, setup: '4-shot, different prompt format', note: 'reported for the base model' },
      ],
    },
  ];

  const events = [
    { id: 'e_1', session_id: 's_a1b2c3', tab_id: 't_1', msg: 'Checkpoint saved at step 23,500 (epoch 47).', level: 'info', source: 'claude', created_at: m(6) },
    { id: 'e_2', session_id: 's_d4e5f6', tab_id: 't_2', msg: 'Rank 16 will stop after its next save to save Kaggle quota.', level: 'info', source: 'claude', created_at: m(5) },
    { id: 'e_3', session_id: null, tab_id: null, msg: 'Memory guard is watching: swap grew 48 MB since the start.', level: 'warn', source: 'claude', created_at: m(9) },
    { id: 'e_4', session_id: 's_g7h8i9', tab_id: null, msg: 'Dedup job paused by the memory guard.', level: 'warn', source: 'claude', created_at: m(9) },
    { id: 'e_5', session_id: 's_a1b2c3', tab_id: 't_1', msg: 'Gradient norm spiked to 41 at step 23,100; loss recovered.', level: 'warn', source: 'claude', created_at: m(14) },
    { id: 'e_6', session_id: 's_d4e5f6', tab_id: 't_2', msg: 'Eval harness paused by you.', level: 'info', source: 'user', created_at: m(25) },
    { id: 'e_7', session_id: 's_a1b2c3', tab_id: 't_1', msg: 'Colab session ended (free GPU time used up). Needs a relaunch.', level: 'error', source: 'claude', created_at: m(40) },
    { id: 'e_8', session_id: null, tab_id: null, msg: `${Box} went to sleep; Colab job rank-8 paused.`, level: 'info', source: 'claude', created_at: m(52) },
    { id: 'e_9', session_id: null, tab_id: null, msg: `${Box} woke up.`, level: 'info', source: 'claude', created_at: m(47) },
    { id: 'e_10', session_id: 's_a1b2c3', tab_id: 't_1', msg: 'Collected CRD paper numbers for comparison.', level: 'info', source: 'research', created_at: m(220) },
    { id: 'e_11', session_id: 's_a1b2c3', tab_id: 't_1', msg: 'Priority set to 1 (user waiting).', level: 'info', source: 'user', created_at: m(95) },
    { id: 'e_13', session_id: 's_a1b2c3', tab_id: 't_1', job_id: 'j_h4', msg: "Relaunching 'distill-v1 student' from its last checkpoint", level: 'info', source: 'claude', created_at: m(360) },
    { id: 'e_14', session_id: 's_a1b2c3', tab_id: 't_1', job_id: 'j_h4', msg: "'distill-v1 student' failed: process exited with code 137 (out of memory)", level: 'error', source: 'claude', created_at: m(320) },
    { id: 'e_12', session_id: 's_d4e5f6', tab_id: 't_2', msg: 'Started lora-r16 on Kaggle P100.', level: 'info', source: 'claude', created_at: m(120) },
  ].sort((a, b) => b.created_at - a.created_at);

  const flags = [
    { id: 'f_1', session_id: 's_a1b2c3', job_id: 'j_1', tab_id: 't_1', rule: 'grad_norm_spike', msg: 'Gradient norm jumped to 41 (normal 1–5) at step 23,100.', created_at: m(14) },
    { id: 'f_2', session_id: 's_d4e5f6', job_id: 'j_3', tab_id: 't_2', rule: 'checkpoint_age', msg: 'lora-r16 has not saved a checkpoint for 19 minutes.', created_at: m(3) },
  ];

  const versions = [
    { id: 'v_1', artifact: 'student model', version: 'distill-v3@ep47', kind: 'model', session_id: 's_a1b2c3', tab_id: 't_1', metric: '71.8% top-1', change: 'added feature-matching loss', source: 'claude', created_at: m(6) },
    { id: 'v_2', artifact: 'student model', version: 'distill-v2', kind: 'model', session_id: 's_a1b2c3', tab_id: 't_1', metric: '68.1% top-1', change: 'temperature 4 KD', source: 'claude', created_at: m(150) },
    { id: 'v_3', artifact: 'teacher logits', version: 'vitb16-cache-1', kind: 'dataset', session_id: 's_a1b2c3', tab_id: 't_1', metric: '', change: 'first 52% cached', source: 'claude', created_at: m(41) },
    { id: 'v_4', artifact: 'train.py', version: 'a91f3c2', kind: 'script', session_id: 's_a1b2c3', tab_id: 't_1', metric: '', change: 'resume from checkpoint mid-epoch', source: 'claude', created_at: m(160) },
    { id: 'v_5', artifact: 'lora config', version: 'r16-alpha32', kind: 'config', session_id: 's_d4e5f6', tab_id: 't_2', metric: 'eval loss 0.97', change: 'rank 16, alpha 32', source: 'claude', created_at: m(120) },
    { id: 'v_6', artifact: 'gsm8k split', version: 'test-400', kind: 'dataset', session_id: 's_d4e5f6', tab_id: 't_2', metric: '', change: 'first 400 test questions for quick evals', source: 'user', created_at: m(100) },
  ];

  const panels = [
    { panel_id: 'curves_distill', tab_id: null, title: 'Student accuracy on CIFAR-100', kind: 'line', source: 'claude', zone: null, updated_at: m(1),
      spec: { x_label: 'step', y_label: 'val accuracy %', series: [
        { name: 'distill-v3', source: 'claude', run: 'distill-v3', metric: 'val_acc' },
        { name: 'distill-v2', source: 'claude', run: 'distill-v2', metric: 'val_acc' },
        { name: 'CRD paper', source: 'research', points: [[0, 75.5], [29500, 75.5]] },
        { name: 'Your target', source: 'user', points: [[0, 73], [29500, 73]] },
      ] } },
    { panel_id: 'curves_lora', tab_id: null, title: 'LoRA eval loss (lower is better)', kind: 'line', source: 'claude', updated_at: m(2),
      spec: { x_label: 'step', y_label: 'eval loss', series: [
        { name: 'rank 16', source: 'claude', run: 'lora-r16', metric: 'eval_loss' },
        { name: 'rank 8', source: 'claude', run: 'lora-r8', metric: 'eval_loss' },
      ] } },
    { panel_id: 'cmp_cifar', tab_id: null, title: 'CIFAR-100 small students', kind: 'comparison', source: 'research', updated_at: m(5),
      spec: { metric: 'top-1 accuracy (%)', higher_is_better: true, rows: [
        { label: 'Ours: distill-v3 (so far)', value: 71.8, source: 'claude', run: 'distill-v3', metric: 'val_acc' },
        { label: 'CRD (Tian et al. 2019)', value: 75.5, source: 'research', source_url: 'https://arxiv.org/abs/1910.10699', note: 'same student size' },
        { label: 'Plain KD (same paper)', value: 73.3, source: 'research', source_url: 'https://arxiv.org/abs/1910.10699' },
        { label: 'Your target', value: 73, source: 'user', note: 'for Monday' },
      ] } },
    { panel_id: 'tile_best', tab_id: null, title: 'Best student so far', kind: 'stat', source: 'claude', updated_at: m(6), spec: { value: '71.8%', label: 'top-1 on CIFAR-100', sub: '+3.7 points over v2' } },
    { panel_id: 'tile_quota', tab_id: null, title: 'Kaggle quota', kind: 'stat', source: 'claude', updated_at: m(10), spec: { value: '17.5 h', label: 'left this week', sub: 'resets Saturday' } },
    { panel_id: 'tile_note', tab_id: null, title: 'What tiny-lm-lora is doing', kind: 'text', source: 'claude', updated_at: m(8), spec: { text: 'Teaching a small language model to solve school maths problems by training only ~0.3% of its weights. Rank 16 is winning so far.' } },
    { panel_id: 'tile_gpuh', tab_id: null, title: 'GPU hours used today', kind: 'bar', source: 'claude', updated_at: m(15), spec: { y_label: 'hours', bars: [
      { label: Box, value: 2.1, source: 'claude' }, { label: 'Colab', value: 1.4, source: 'claude' }, { label: 'Kaggle', value: 1.7, source: 'claude' }, { label: 'Your budget', value: 6, source: 'user' },
    ] } },
    { panel_id: 'tile_table', tab_id: null, title: 'Temperature sweep (5 epochs)', kind: 'table', source: 'claude', updated_at: m(240), spec: { columns: ['Temperature', 'Val acc %', 'Notes'], rows: [[2, 41.2, 'too sharp'], [4, 44.8, 'chosen'], [8, 43.1, 'too soft']] } },
    { panel_id: 't1_loss', tab_id: 't_1', title: 'Student vs teacher loss', kind: 'line', source: 'claude', updated_at: m(1),
      spec: { x_label: 'step', y_label: 'loss', series: [
        { name: 'student train loss', source: 'claude', run: 'distill-v3', metric: 'train_loss' },
        { name: 'teacher (fixed)', source: 'claude', run: 'distill-v3', metric: 'teacher_loss' },
      ] } },
    { panel_id: 't2_rank', tab_id: 't_2', title: 'Accuracy by LoRA rank', kind: 'bar', source: 'claude', updated_at: m(26), spec: { y_label: 'GSM8K accuracy %', bars: [
      { label: 'base model', value: 28.4, source: 'claude' }, { label: 'rank 8 (partial)', value: 34.0, source: 'claude' }, { label: 'rank 16 (partial)', value: 38.2, source: 'claude' }, { label: 'Qwen2 report (4-shot)', value: 58.5, source: 'research' },
    ] } },
  ];

  const state = {
    platform,
    server: { version: '0.1.0', started_at: m(400), pid: 4242, rss_mb: 61, uptime_s: 24000, mac_awake: true, last_wake_at: m(47),
      publish: { last_at: m(37), last_ok: true, last_error: null, site_url: 'https://example.com', auto_minutes: 0, configured: true } },
    mac: { cpu_pct: 63, cores: 12, ram_total_gb: 36, ram_available_gb: 13.4, ram_used_pct: 62.8, pressure: 'normal', swap_used_mb: 48, swap_total_mb: 2048, gpu_pct: 71, ts: T,
      fans: [{ rpm: 3720, max: 5900 }, { rpm: 3890, max: 6300 }], thermal: 'fair' },
    heat: { limit_rpm: 3500, status: 'over', level: 2, since: m(3), action: 'Slowing distill-v3 student to 75% (level 2 of 5)' },
    guard: { mode: 'growth', status: 'watch', reason: 'Swap grew 48 MB since the start (limit 64 MB)', swap_baseline_mb: 0, headroom_gb: 8, free_gb: 13.4, last_action: 'paused j_7', last_action_at: m(9) },
    cloud: {
      colab: { session_id: 's_a1b2c3', backend: 'colab', gpu: 'Tesla T4', gpu_count: 1, vram_total_gb: 15, vram_used_gb: 0, runtime_left_min: 0, ts: m(40) },
      kaggle: { session_id: 's_d4e5f6', backend: 'kaggle', gpu: 'Tesla P100', gpu_count: 1, vram_total_gb: 16, vram_used_gb: 11.8, weekly_quota_left_h: 17.5, weekly_quota_total_h: 30, ts: m(1) },
    },
    settings: { backends: { mac: true, colab: true, kaggle: true }, ram_headroom_gb: 8, guard_mode: 'growth', swap_growth_mb: 64, pause_cloud_on_sleep: false, keep_warm_minutes: 20, stall_steps: 500, public_site_url: 'https://example.com', wake_grace_s: 180,
      cpu_cap_pct: 0, gpu_cap_pct: 0, mac_gpu_slots: 1, fan_limit: 'balanced', fan_max_rpm: 4000, max_cpu_cores: 8, max_ram_gb: 24, max_mac_jobs: 1 },
    sessions, tabs, jobs, leases, mockArchive, mac_history:samples,
    queue: leases.filter((l) => l.status === 'queued'),
    events, flags, versions,
    baselines: tabs.flatMap((t) => t.baselines),
    panels, metrics,
  };
  if (platform !== 'macos') {
    delete state.mac.fans; delete state.mac.thermal;
    state.heat = { limit_rpm: null, status: 'ok', level: 0, since: null, action: '' };
    state.settings.fan_limit = 'full';
    state.jobs = state.jobs.map(({ throttle, ...j }) => j.reason === 'heat' ? { ...j, reason: 'guard' } : j);
  }
  return state;
}

// Simulates the 2 s `sys` events plus a little training progress.
export function tickMock(s) {
  const T = Date.now() / 1000;
  const j = (v, d, lo, hi) => Math.max(lo, Math.min(hi, v + (Math.random() - 0.5) * d));
  const mac = { ...s.mac, cpu_pct: j(s.mac.cpu_pct, 12, 20, 98), gpu_pct: j(s.mac.gpu_pct, 10, 30, 99), ram_available_gb: j(s.mac.ram_available_gb, 0.6, 9, 16), ts: T };
  mac.ram_used_pct = 100 * (1 - mac.ram_available_gb / mac.ram_total_gb);
  if (Array.isArray(s.mac.fans)) mac.fans = s.mac.fans.map((f) => ({ ...f, rpm: Math.round(j(f.rpm, 120, 3300, 4100)) }));
  const jobs = s.jobs.map((x) => {
    if (x.state !== 'running') return x;
    const step = Math.min(x.total_steps, x.step + 25);
    return { ...x, step, progress: step / x.total_steps, last_progress_at: T, updated_at: T };
  });
  return { ...s, mac, jobs, guard: { ...s.guard, free_gb: mac.ram_available_gb } };
}
