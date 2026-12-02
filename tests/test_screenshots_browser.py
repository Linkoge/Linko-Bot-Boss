"""Real Chromium: collapsed Screenshots line, adaptive previews, in-app viewer."""
import struct
import zlib

from test_model_picker_browser import browser_context, page, server  # noqa: F401


def png(width, height, color=(200, 90, 110)):
    def chunk(kind, data):
        body = kind + data
        return struct.pack('>I', len(data)) + body + struct.pack('>I', zlib.crc32(body))
    row = b'\x00' + bytes(color) * width
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(row * height)) + chunk(b'IEND', b''))


FILES = [('a1', 'main-phone-menu.png', 390, 780), ('a2', 'main-phone-top.png', 390, 780),
         ('a3', 'main-desktop.png', 1200, 700), ('a4', 'notes.txt', 0, 0)]
RENDER = """(files)=>{
  const row=document.createElement('div');row.className='message assistant';row.id='shot-fixture';
  document.getElementById('messages').append(row);
  renderMessageAttachments(row,{attachments:files.map(([id,name,w,h])=>({id,name,mime:w?'image/png':'text/plain'}))});
}"""


def test_closed_line_adaptive_grid_and_viewer(page):  # noqa: F811
    requested = []
    sizes = {i: (w, h) for i, _, w, h in FILES}

    def serve(route):
        identifier = route.request.url.rsplit('/', 1)[1]
        requested.append(identifier)
        route.fulfill(status=200, body=png(*sizes[identifier]), headers={'Content-Type': 'application/octet-stream'})
    page.route('**/api/attachments/a*', serve)
    page.evaluate(RENDER, FILES)
    toggle = page.locator('#shot-fixture .shots-toggle')
    assert toggle.inner_text() == '▸ Screenshots (3)'
    assert page.locator('#shot-fixture .attachment-card, #shot-fixture .message-attachments a').count() == 1  # the txt file
    assert page.locator('#shot-fixture .shot').count() == 0 and requested == []
    toggle.click()
    assert toggle.inner_text() == '▾ Screenshots (3)'
    page.wait_for_function("()=>document.querySelectorAll('#shot-fixture .shot.portrait,#shot-fixture .shot.landscape').length===3")
    tiles = page.locator('#shot-fixture .shot')
    first, second, wide = (tiles.nth(i).bounding_box() for i in range(3))
    assert abs(first['y'] - second['y']) < 2 and second['x'] > first['x']
    assert wide['y'] > first['y'] and wide['width'] > first['width'] * 1.5
    css = page.evaluate("()=>[...document.querySelectorAll('#shot-fixture .shot img')].map(i=>i.getBoundingClientRect().width<=i.naturalWidth/devicePixelRatio+1)")
    assert css == [True, True, True]
    assert tiles.nth(0).locator('.shot-name').inner_text() == 'main-phone-menu'
    tiles.nth(0).click()
    viewer = page.locator('.shot-viewer')
    assert viewer.locator('.shot-close').is_visible() and viewer.locator('.shot-download').get_attribute('download') == 'main-phone-menu.png'
    page.keyboard.press('ArrowRight')
    assert 'main-phone-top' in viewer.locator('.shot-viewer-name').inner_text()
    page.keyboard.press('Escape')
    assert page.locator('.shot-viewer').count() == 0
    toggle.click()
    assert toggle.inner_text() == '▸ Screenshots (3)' and not page.locator('#shot-fixture .shots-grid').is_visible()
