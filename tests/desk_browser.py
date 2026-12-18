"""Offline UI smoke test. Run with python tests/desk_browser.py and Playwright Chromium."""
import ast
import os
import shutil
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ['BOT_A_BASELINE', 'BOT_B_MOMENTUM', 'BOT_C_TWO_CANDLE_OR', 'BOT_D_COMBINED']


def fixture():
    # Render the actual template literals without importing the trading application.
    tree = ast.parse((ROOT / 'dashboard.py').read_text(encoding='utf8'))
    route = next(f for f in tree.body if getattr(f, 'name', '') == 'dashboard')
    html = ''
    for node in route.body:
        if not isinstance(node, (ast.Assign, ast.AugAssign)):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if getattr(target, 'id', '') != 'html':
            continue
        parts = node.value.values if isinstance(node.value, ast.JoinedStr) else [node.value]
        for part in parts:
            if isinstance(part, ast.Constant):
                html += part.value
            elif isinstance(part, ast.FormattedValue):
                expr = ast.unparse(part.value)
                if expr.startswith('render_tournament_profile_settings'):
                    html += ''.join(f'<div class="item tournament-profile-card" data-profile-id="{k}"><input name="{k}"></div>' for k in PROFILES)
                elif expr.startswith('render_pending_exit_panel'):
                    html += '<div class="card" id="warning-test">Unresolved Exit Orders</div>'
                elif expr == 'symbol':
                    html += 'SPY'
                else:
                    html += '1'
    return html


def run():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH') or shutil.which('chromium'), args=['--no-sandbox'])
        page = browser.new_page(viewport={'width': 1280, 'height': 800})
        errors, requests = [], []
        page.on('pageerror', lambda error: errors.append(str(error)))
        def respond(route):
            path = route.request.url.split('desk.test')[-1]
            if path == '/':
                route.fulfill(content_type='text/html', body=fixture())
            elif path in ('/static/desk.css','/static/desk.js'):
                route.fulfill(path=ROOT / path[1:])
            else:
                requests.append(path)
                route.abort()
        page.route('**/*', respond)
        page.add_init_script("""window.setInterval=()=>0;
            window.fetch=async url=>({ok:true,json:async()=>({dates:[],options:[],positions:[],position_sync:"OK",account:{environment_label:'Test'}})});
        """)
        page.goto('http://desk.test/')
        page.set_default_timeout(2200)
        assert not errors, errors
        def click(label):
            page.get_by_role('button', name=label, exact=True).click()
        def visible(css):
            return page.locator(css).is_visible()
        assert visible('#desk-summary') and not visible('#settings-form')
        page.evaluate("""() => {
          window.hawkDesk.update({bullish_score:4,bearish_score:1,confidence:3,dominance_percent:80,
            entry_preview:{symbol:"SPY",limit:30,quantity:1,max_age:5,scan_age:6,locked:"CALL",preference:"CALL",
              CALL:{symbol:"SPYTEST",strike:502,expiration:"2026-12-18",age:.4,cost:27,fresh:true,fits:true},
              PUT:{symbol:"SPYTESTPUT",strike:498,expiration:"2026-12-18",age:8,cost:24,fresh:false,fits:true}},
            signal_limits:{signals:2,confidence:4,dominance:60,momentum:true,breakout:true},
            pending_entry:{active:true,direction:'CALL',option_symbol:'SPYTEST',time_remaining_seconds:73,
                momentum_status:'PASS',current_momentum_gain_percent:1.2,required_confirmation_percent:1,current_breakout_candle:1,required_breakout_candles:2}});
        }""")
        summary = page.inner_text('#desk-summary')
        assert all(s in summary for s in ['3/4', '1/2','SPYTEST','73s']), summary
        assert all(s in summary for s in ["CALL · Locked", "SPYTESTPUT", "$27.00", "8.00s · Stale", "0.40s · Fresh"]), summary
        assert "Â" not in summary
        if os.getenv('DESK_SCREENSHOT'):
            page.screenshot(path='/tmp/desk.png')
        def tick():
            page.evaluate("""() => {
                renderTournamentDecisions({}, {}, {}, {});
                renderTournamentTrades(TOURNAMENT_PROFILES.map(([profile_id])=>({profile_id})));
                renderTournamentCandidateTransitions({BOT_B_MOMENTUM:{candidate_transitions:[{}]}});
                document.querySelector('#strategy-research-cards').innerHTML=TOURNAMENT_PROFILES.map(([id])=>'<article data-profile-id="'+id+'">'+id+'</article>').join('');
            }""")
        for letter, profile in zip('ABCD', PROFILES):
            click('Bot '+letter)
            tick()
            for title in ['Decision','Trades','Results']:
                click(title)
                tick()
                items = page.locator('[data-view] [data-profile-id]:visible')
                assert items.count() == 1 and items.first.get_attribute('data-profile-id') == profile, title
                assert visible('#warning-test') and not visible('#sim-tools')
        click('Transitions')
        assert visible('[data-view=events] .desk-empty')
        click('Research')
        click("Pipeline")
        page.locator("[data-view=sim] > details > summary").click()
        click("Bot A")
        assert visible("#tournament-decision-cards")
        click("Research")
        click('All simulations')
        assert page.locator('#tournament-trades-body tr:visible').count() == 4
        click('Settings')
        click('Simulations')
        page.locator('#profile-tabs button').nth(1).click()
        page.fill('[name=BOT_B_MOMENTUM]', '42')
        click('My bot')
        click('Settings')
        assert page.input_value('[name=BOT_B_MOMENTUM]') == '42'
        assert page.evaluate("new FormData(document.querySelector('#settings-form')).has('BOT_A_BASELINE')")
        click('My bot')
        click('Entry history')
        page.reload()
        assert visible('#pending-entry-history-content')
        page.set_viewport_size({'width':390, 'height':844})
        click('Bot C')
        tick()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        assert not errors and not requests, (errors,requests)
        browser.close()
        print('Dashboard browser checks passed')


if __name__ == '__main__':
    run()
