import { expect, test } from 'bun:test'
import { kernel } from '../../mod/hooks/core.ts'
import { GOLDENS, goldenFailures } from '../../mod/hooks/golden/index.ts'

// The kernel's goldens under Bun (`BUN_BE_BUN=1 opencode test agy-plugin/test`),
// the same cases and the same kernel.js that mod/hooks/kernel.test.ts and
// opencode-plugin/test/kernel.test.ts run (#1356, #1992).
test('every golden case holds on the committed kernel under agy-plugin Bun', () => {
  expect(goldenFailures(kernel, GOLDENS)).toEqual([])
})
