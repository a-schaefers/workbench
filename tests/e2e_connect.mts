// The Connect view's checks in a real browser (#1724). e2e_chat.mts calls check(page, ctx) once per
// device, on a page with the key and the server up (E2eCtx, as e2e_settings.mts says); the page is left
// on the view it was on. Its tokens made and refused, and its live redraws, are e2e_live.mts's.
import { sections } from './e2e_sections.mts'

export async function check(page: any, ctx: E2eCtx) {
  const was = await page.evaluate(() => WB.current())
  try {
    await ctx.check('Connect: the bar lists Programs connected, Connect a program and The orchestrator agent, each heading with its line, and a click brings it into view (2026-12-04)', async () => {
      await sections(page, ctx, 'connect', ['tokens', 'ways', 'agent'])
      // every card kept, under its section: the tokens and their check first, the ways in, then the agent's own
      const got = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll<HTMLElement>('#connect-body .set-section')]
        .map(s => [s.dataset.section, [...s.querySelectorAll<HTMLElement>('.cn-card')].map(c => c.id || c.getAttribute('aria-labelledby'))])))
      if (JSON.stringify(got) !== JSON.stringify({ tokens: ['cn-tokens', 'cn-check-h'], ways: ['cn-http', 'cn-mcp', 'cn-a2a', 'cn-skill'],
        agent: ['cn-cli', 'cn-mod', 'cn-opencode'] })) throw new Error(JSON.stringify(got))
    })
  } finally { await ctx.goTo(was) }
}
