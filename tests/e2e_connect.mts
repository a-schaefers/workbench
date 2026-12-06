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
        agent: ['cn-cli', 'cn-mod', 'cn-opencode', 'cn-driver', 'cn-controls'] })) throw new Error(JSON.stringify(got))
    })
    await ctx.check('Connect: Set the model and effort shows the GET, the POST, the MCP tool, the script\'s flags and the server\'s three requests (2026-12-05)', async () => {
      // the owner: other integrations than his own must find how to set the orchestrator's model and effort
      const got = await page.evaluate(() => {
        const card = document.getElementById('cn-driver')!
        return { head: card.querySelector('h3')?.textContent, text: card.textContent || '',
          pre: [...card.querySelectorAll<HTMLElement>('.cn-pre')].map(p => p.textContent || '') }
      })
      if (got.head !== 'Set the model and effort') throw new Error(JSON.stringify(got))
      for (const said of ['GET /api/v1/driver', 'POST /api/v1/driver', 'set_driver', '--effort'])
        if (!got.text.includes(said)) throw new Error(`no ${said}: ${got.text}`)
      if (got.pre.length !== 1 || (got.pre[0].match(/\/driver\b/g) || []).length < 3) throw new Error(JSON.stringify(got.pre))
    })
    await ctx.check('Connect: See its usage, compact it shows the usage, activity, mode and compact routes and the server\'s four requests (2026-12-05)', async () => {
      const got = await page.evaluate(() => {
        const card = document.getElementById('cn-controls')!
        return { head: card.querySelector('h3')?.textContent, text: card.textContent || '',
          pre: [...card.querySelectorAll<HTMLElement>('.cn-pre')].map(p => p.textContent || '') }
      })
      if (got.head !== 'See its usage, compact it') throw new Error(JSON.stringify(got))
      for (const said of ['GET /api/v1/usage', 'GET /api/v1/activity', 'GET /api/v1/mode', 'POST /api/v1/compact', 'Shift+Tab'])
        if (!got.text.includes(said)) throw new Error(`no ${said}: ${got.text}`)
      if (got.pre.length !== 1 || !['/usage', '/activity', '/mode', '/compact'].every(p => got.pre[0].includes(`/api/v1${p}`))) throw new Error(JSON.stringify(got.pre))
    })
  } finally { await ctx.goTo(was) }
}
