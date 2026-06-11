import itertools

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from dcim.choices import LinkStatusChoices
from dcim.models import Cable, CablePath, Device, DeviceRole, DeviceType, Interface, Manufacturer, Site
from dcim.validation import AnomalyType, CablePathAnomaly, validate_cablepaths


class CablePathValidationTestCase(TestCase):
    """
    Test the CablePath integrity validation functions.
    """
    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        cls.site = Site.objects.create(name='Site', slug='site')
        cls.device = Device.objects.create(
            site=cls.site, device_type=device_type, role=role, name='Test Device'
        )

    def _create_cable(self, a_terminations, b_terminations, status=LinkStatusChoices.STATUS_CONNECTED):
        cable = Cable(a_terminations=a_terminations, b_terminations=b_terminations, status=status)
        cable.save()
        return cable

    def _corrupt_path(self, cp, new_path):
        """
        Replace a CablePath's path data directly, bypassing save() side effects.
        """
        cp.path = new_path
        cp._nodes = list(itertools.chain(*new_path))
        CablePath.objects.filter(pk=cp.pk).update(path=cp.path, _nodes=cp._nodes)

    def test_valid_path_no_anomalies(self):
        """
        A correctly formed path should produce zero anomalies.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        anomalies = validate_cablepaths()
        self.assertEqual(len(anomalies), 0)

    def test_stale_node_detection(self):
        """
        Deleting a cable node reference without updating the path should flag a stale node.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        # Verify path is clean
        self.assertEqual(len(validate_cablepaths()), 0)

        # Corrupt: replace cable node with a non-existent ID
        cp = CablePath.objects.first()
        cable_ct_id = ContentType.objects.get_for_model(Cable).pk
        corrupted_path = list(cp.path)
        corrupted_path[1] = [f'{cable_ct_id}:999999']
        self._corrupt_path(cp, corrupted_path)

        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        stale = [a for a in anomalies if a.anomaly_type == AnomalyType.STALE_NODE]
        self.assertGreater(len(stale), 0)
        self.assertIn('999999', stale[0].details['node_repr'])

    def test_loop_detection(self):
        """
        A path where the same node appears in non-adjacent hops should flag a loop.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        # Corrupt: make destination hop reference the same node as origin
        cp = CablePath.objects.first()
        corrupted_path = list(cp.path)
        corrupted_path[2] = corrupted_path[0]  # Duplicate origin at destination
        self._corrupt_path(cp, corrupted_path)

        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        loops = [a for a in anomalies if a.anomaly_type == AnomalyType.LOOP]
        self.assertGreater(len(loops), 0)

    def test_endpoint_type_mismatch(self):
        """
        A complete path with incompatible endpoint types should be flagged.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        # Force a complete path to have an incompatible endpoint type
        # by replacing the destination with a fake content type reference.
        # PowerOutlet -> Interface is incompatible (PowerOutlet only works with PowerPort).
        from dcim.models import PowerOutlet
        po_ct = ContentType.objects.get_for_model(PowerOutlet)
        if_ct = ContentType.objects.get_for_model(Interface)

        cp = CablePath.objects.filter(is_complete=True).first()
        if cp is None:
            self.skipTest('No complete CablePath found to test endpoint mismatch')

        corrupted_path = list(cp.path)
        # Replace origin with PowerOutlet type (but using a non-existent ID
        # so it'll also be stale - we need to create a real PowerOutlet)
        po = PowerOutlet.objects.create(device=self.device, name='PO1')
        corrupted_path[0] = [f'{po_ct.pk}:{po.pk}']
        # Destination remains Interface
        corrupted_path[-1] = [f'{if_ct.pk}:{if2.pk}']
        self._corrupt_path(cp, corrupted_path)

        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        mismatches = [a for a in anomalies if a.anomaly_type == AnomalyType.ENDPOINT_TYPE_MISMATCH]
        self.assertGreater(len(mismatches), 0)
        self.assertEqual(mismatches[0].details['origin_type'], 'poweroutlet')
        self.assertEqual(mismatches[0].details['destination_type'], 'interface')

    def test_structural_even_hop_count(self):
        """
        A path with an even number of hops should be flagged.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        # Truncate path to 2 hops (even)
        cp = CablePath.objects.first()
        corrupted_path = cp.path[:2]
        self._corrupt_path(cp, corrupted_path)

        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        structural = [a for a in anomalies if a.anomaly_type == AnomalyType.STRUCTURAL_ODD_HOPS]
        self.assertEqual(len(structural), 1)
        self.assertEqual(structural[0].details['hop_count'], 2)

    def test_structural_empty_hop(self):
        """
        A path containing an empty hop should be flagged.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        cp = CablePath.objects.first()
        corrupted_path = list(cp.path)
        corrupted_path[1] = []  # Empty cable hop
        self._corrupt_path(cp, corrupted_path)

        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        empty = [a for a in anomalies if a.anomaly_type == AnomalyType.STRUCTURAL_EMPTY_HOP]
        self.assertEqual(len(empty), 1)
        self.assertEqual(empty[0].details['hop_index'], 1)

    def test_structural_empty_path(self):
        """
        A CablePath with a completely empty path should be flagged.
        """
        cp = CablePath.objects.create(path=[], is_complete=False)
        anomalies = validate_cablepaths(queryset=CablePath.objects.filter(pk=cp.pk))
        empty = [a for a in anomalies if a.anomaly_type == AnomalyType.STRUCTURAL_EMPTY_PATH]
        self.assertEqual(len(empty), 1)

    def test_queryset_filtering(self):
        """
        validate_cablepaths() should respect queryset filtering.
        """
        if1 = Interface.objects.create(device=self.device, name='eth0', type='1000base-t')
        if2 = Interface.objects.create(device=self.device, name='eth1', type='1000base-t')
        self._create_cable([if1], [if2])

        # All paths should be clean
        all_anomalies = validate_cablepaths()
        self.assertEqual(len(all_anomalies), 0)

        # Empty queryset should return nothing
        none_anomalies = validate_cablepaths(queryset=CablePath.objects.none())
        self.assertEqual(len(none_anomalies), 0)

    def test_anomaly_to_dict(self):
        """
        CablePathAnomaly.to_dict() should produce the correct structure.
        """
        anomaly = CablePathAnomaly(
            cablepath_id=42,
            anomaly_type=AnomalyType.STALE_NODE,
            message='Test message',
            details={'node_repr': '1:999'},
        )
        d = anomaly.to_dict()
        self.assertEqual(d['cablepath_id'], 42)
        self.assertEqual(d['anomaly_type'], 'stale_node')
        self.assertEqual(d['message'], 'Test message')
        self.assertEqual(d['details']['node_repr'], '1:999')

    def test_validate_method_on_model(self):
        """
        CablePath.validate() should return the same anomalies as the module function.
        """
        cp = CablePath.objects.create(path=[], is_complete=False)
        anomalies = cp.validate()
        self.assertEqual(len(anomalies), 1)
        self.assertEqual(anomalies[0].anomaly_type, AnomalyType.STRUCTURAL_EMPTY_PATH)
        self.assertEqual(anomalies[0].cablepath_id, cp.pk)
