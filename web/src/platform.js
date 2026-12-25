// Wording that depends on the computer the coordinator runs on. The state (and the public snapshot) carries
// `platform`: "macos" | "windows" | "linux"; missing means "macos". The data keys stay the same everywhere
// (state.mac, backend "mac", mac_gpu_slots…): only what people read changes.
const NAMES = { macos: 'Mac', windows: 'PC', linux: 'computer' };
let platform = 'macos';

export function setPlatform(value) { platform = Object.hasOwn(NAMES, value) ? value : 'macos'; }
export const getPlatform = () => platform;
export const isMac = () => platform === 'macos';
// "this Mac" / "this PC" / "this computer"
export const machine = () => NAMES[platform];
// at the start of a label: "Mac" / "PC" / "Computer"
export const Machine = () => platform === 'linux' ? 'Computer' : NAMES[platform];
// Fan readings and the fan limit: macOS, or any system that does report fans.
export const hasFans = state => isMac() || !!state?.mac?.fans?.length;
// A server message may name the machine either way.
export const ANY_MACHINE = '(?:Mac|PC|computer)';
