"""Android primitives; same ASCII input limitation as the original controller."""
import shlex


def commands(proposal):
    kind=proposal['action']
    if kind=='back':return [['shell','input','keyevent','4']]
    x,y=proposal['x'],proposal['y']
    if kind=='tap':return [['shell','input','tap',str(x),str(y)]]
    if kind=='scroll':return [['shell','input','swipe',str(x),str(y),str(proposal['end_x']),str(proposal['end_y']),'500']]
    if kind=='input_text':
        text=proposal['text']
        if not text or any(ord(c)>127 or ord(c)<32 for c in text):
            raise ValueError('Android adapter supports printable ASCII input only; do not deliver partial text')
        return [['shell','input','tap',str(x),str(y)],['shell','input','text',shlex.quote(text.replace(' ','%s'))]]
    raise ValueError('unsupported operation')
