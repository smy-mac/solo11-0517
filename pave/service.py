"""Public event dispatcher shared by command line clients and offline fixtures."""
from . import joint, mix, strip, topup

COMMANDS = {'mix': dict(mix.COMMANDS, **{'topup-' + k: v for k, v in topup.COMMANDS.items()}),
            'strip': strip.COMMANDS, 'joint': joint.COMMANDS}


def execute(store, system, action, event):
    return store.apply(f'{system}.{action}', event, COMMANDS[system][action])
