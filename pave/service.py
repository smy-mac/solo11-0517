"""Public event dispatcher shared by command line clients and offline fixtures."""
from . import joint, mix, roller, strip

COMMANDS = {'mix': mix.COMMANDS, 'strip': strip.COMMANDS,
            'joint': joint.COMMANDS, 'roller': roller.COMMANDS}


def execute(store, system, action, event):
    return store.apply(f'{system}.{action}', event, COMMANDS[system][action])
