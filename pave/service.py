"""Public event dispatcher shared by command line clients and offline fixtures."""
from . import isolation, joint, mix, strip

COMMANDS = {'mix': mix.COMMANDS, 'strip': strip.COMMANDS, 'joint': joint.COMMANDS,
            'isolation': isolation.COMMANDS}


def execute(store, system, action, event):
    return store.apply(f'{system}.{action}', event, COMMANDS[system][action])
