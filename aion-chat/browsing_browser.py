"""Opt-in client of the root-controlled public browser pilot.

No direct page networking, no credentials, no service management. A disabled
or non-allowlisted URL retains the existing Tavily behavior.
"""
import base64
import os
from pathlib import Path
from browser_service import config, exchange, RENDER_SOCKET, RENDER_MAX
from browser_pilot import PilotError

CONFIG=Path('/opt/animalshome-browser-pilot/service/config.json')


def configured_policy():
    if os.environ.get('ANIMALSHOME_BROWSER_PILOT') != '1':
        return None
    try:
        policy,_=config(CONFIG)
        return policy
    except (OSError,ValueError,PilotError):
        return None


class BrowserAdapter:
    def accepts(self,url):
        policy=configured_policy()
        if policy is None:
            return False
        try:
            policy.url(url)
            return True
        except PilotError:
            return False

    async def read(self,url):
        policy=configured_policy()
        if policy is None:
            raise PilotError('浏览器未启用')
        target=policy.url(url)
        data=await exchange(RENDER_SOCKET,{'url':target,'screenshot':True},RENDER_MAX,timeout=45)
        if (set(data)!={'ok','url','title','text','links','screenshot'} or data['url']!=target
                or not isinstance(data['text'],str) or not isinstance(data['title'],str)
                or len(data['text'])>20000 or len(data['title'])>300):
            raise PilotError('浏览器返回无效材料')
        image=None
        if data['screenshot'] is not None:
            if not isinstance(data['screenshot'],str) or len(data['screenshot'])>1_333_336:
                raise PilotError('截图过大或无效')
            image=base64.b64decode(data['screenshot'],validate=True)
            if not valid_jpeg(image):
                raise PilotError('截图过大或无效')
        return {'url':url,'title':data['title'],'raw_content':data['text'],'screenshot':image}


def valid_jpeg(image):
    return isinstance(image,bytes) and 4<=len(image)<=1_000_000 and image.startswith(b'\xff\xd8') and image.endswith(b'\xff\xd9')
