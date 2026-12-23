// Invite links: `/i/<code>`, which is also exactly what a member's QR code holds.
// A plain web address on purpose, so any phone's camera can read it.

export const APP_STORE_URL = "https://apps.apple.com/app/id6794099197";

export function inviteUrl(code) {
  return `${window.location.origin}/i/${code}`;
}

// iPhones only: the app isn't offered on iPad, and there's no Android listing.
export function isIPhone(userAgent = navigator.userAgent) {
  return /iPhone|iPod/.test(userAgent);
}

// Its own function so tests can stand in for it (jsdom can't navigate).
export function openAppStore() {
  window.location.assign(APP_STORE_URL);
}
