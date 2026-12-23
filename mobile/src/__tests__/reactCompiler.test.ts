/**
 * The suite must test the code that ships, which the React Compiler rewrites.
 *
 * If `jest.config.js` stops applying it, nothing else fails — the other tests go
 * on passing against code nobody runs, which is how a thread that never got
 * marked read reached people's phones. So this asks the question directly.
 */

import { useMarkThreadRead } from '@/useMarkThreadRead';

it('compiles app code with the React Compiler, as the app does', () => {
  // Every function the compiler rewrites opens by allocating its memo cache, `$`.
  expect(useMarkThreadRead.toString()).toMatch(/\$ = .*\(\d+\);/);
});
