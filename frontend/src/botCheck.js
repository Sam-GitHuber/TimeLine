import { api } from "./api.js";

/**
 * Do the small calculation the server asks for before a sign-up, and return the
 * answer to send with the form. See docs/reference/accounts.md § Limits on
 * sign-up.
 *
 * It runs in web workers, so typing stays smooth, and the solver is only
 * downloaded by the page that needs it.
 */
export async function solveBotCheck() {
  const [challenge, { solveChallengeWorkers }, { default: SolverWorker }] =
    await Promise.all([
      api.getSignUpChallenge(),
      import("altcha/lib"),
      import("altcha/workers/pbkdf2?worker"),
    ]);
  const solution = await solveChallengeWorkers({
    challenge,
    concurrency: Math.min(4, navigator.hardwareConcurrency || 2),
    createWorker: () => new SolverWorker(),
  });
  if (!solution) throw new Error("The sign-up check took too long");
  return btoa(JSON.stringify({ challenge, solution }));
}
