import os

from stellar_sdk import Keypair

# The development settings require BRIBE_WALLET_SIGNER; tests sign with their own keypairs,
# so a throwaway signer generated per run is enough to load them.
os.environ['BRIBE_WALLET_SIGNER'] = Keypair.random().secret

from config.settings.dev import *  # noqa: E402,F401,F403
