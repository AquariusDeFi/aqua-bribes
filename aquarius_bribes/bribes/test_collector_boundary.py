"""Collector boundaries with synthetic routing responses and no network."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase
from stellar_sdk import Account, Asset, Keypair, Network, TransactionBuilder

from aquarius_bribes.bribes import bribe_processor
from aquarius_bribes.bribes.exceptions import NoPathForConversionError
from aquarius_bribes.bribes.models import Bribe


class CollectorBoundaryTests(TestCase):
    def setUp(self):
        self.payer = Keypair.random()
        self.aqua = Asset("AQUA", Keypair.random().public_key)
        self.collector = bribe_processor.BribeProcessor(self.payer.public_key, None, self.aqua)
        self.collector.horizon = Mock()
        self.collector.has_trustline = Mock(return_value=True)
        self.minimum = Decimal("100000")
        config = patch.object(bribe_processor, "config", SimpleNamespace(CONVERTATION_AMOUNT=self.minimum))
        config.start()
        self.addCleanup(config.stop)

    def prepare(self, amount, code="AQUA"):
        grant = Bribe(asset_code=code, asset_issuer=self.aqua.issuer, amount=Decimal(amount),
                      claimable_balance_id="00000000" + "ab" * 32, status=Bribe.STATUS_PENDING)
        builder = TransactionBuilder(Account(self.payer.public_key, 7), Network.TESTNET_NETWORK_PASSPHRASE, 100).set_timeout(60)
        tx = self.collector.claim_and_convert(grant, using_builder=builder).build()
        return grant, tx

    def test_collector_aqua_minimum_and_remainder(self):
        with self.assertRaises(NoPathForConversionError):
            self.prepare("99999.9999999")
        for value in ("100000", "100000.0000001"):
            with self.subTest(value=value):
                grant, tx = self.prepare(value)
                claim, = tx.transaction.operations
                self.assertEqual(claim.balance_id, grant.claimable_balance_id)
                with patch.object(grant, "save"):
                    self.collector.process_response({"hash": tx.hash_hex()}, grant, tx)
                self.assertEqual(grant.amount_aqua, self.minimum)
                self.assertEqual(grant.amount_for_bribes, Decimal(value) - self.minimum)
        self.collector.horizon.submit_transaction.assert_not_called()

    def test_conversion_caps_source_and_requires_a_route(self):
        quote = self.collector.horizon.strict_receive_paths.return_value.call
        quote.return_value = {"_embedded": {"records": []}}
        with self.assertRaises(NoPathForConversionError):
            self.prepare("5", "USD")
        quote.return_value = {"_embedded": {"records": [{"path": []}]}}
        grant, tx = self.prepare("5", "USD")
        claim, conversion = tx.transaction.operations
        self.assertEqual(claim.balance_id, grant.claimable_balance_id)
        self.assertEqual((conversion.send_asset, Decimal(conversion.send_max)), (grant.asset, grant.amount))
        self.assertEqual((conversion.dest_asset, Decimal(conversion.dest_amount)), (self.aqua, self.minimum))
        self.collector.horizon.submit_transaction.assert_not_called()
