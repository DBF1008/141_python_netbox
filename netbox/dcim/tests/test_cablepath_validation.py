import io
import itertools

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from circuits.models import CircuitTermination, ProviderNetwork
from dcim.checks import check_cablepath_integrity
from dcim.constants import COMPATIBLE_TERMINATION_TYPES
from dcim.integrity import (
    CablePathIssueType,
    _domain_of,
    _is_terminal_model,
    validate_cablepath,
    validate_cablepaths,
)
from dcim.models import (
    Cable,
    CablePath,
    Device,
    DeviceRole,
    DeviceType,
    FrontPort,
    Interface,
    Manufacturer,
    PowerPort,
    RearPort,
    Site,
)
from dcim.tests.utils import BaseCablePathTestCase
from dcim.utils import object_to_path_node
from utilities.testing import APITestCase


class CablePathValidationTestCase(BaseCablePathTestCase):
    """
    Test integrity validation of CablePaths: detection of broken references, loops, termination-type mismatches, and
    _nodes/path desynchronization, plus the Django system check and management command.
    """

    def _build_simple_path(self, suffix=''):
        """
        Create a real [Interface] --Cable-- [Interface] path and return (interface_a, interface_b, forward_path).
        """
        interface_a = Interface.objects.create(device=self.device, name=f'if-a{suffix}')
        interface_b = Interface.objects.create(device=self.device, name=f'if-b{suffix}')
        cable = Cable(a_terminations=[interface_a], b_terminations=[interface_b])
        cable.save()
        interface_a.refresh_from_db()
        return interface_a, interface_b, CablePath.objects.get(pk=interface_a._path_id)

    def _corrupt(self, cablepath, path):
        """
        Overwrite a CablePath's path/_nodes via an UPDATE (bypassing save()/signals) and return the refreshed instance.
        """
        nodes = list(itertools.chain.from_iterable(path))
        CablePath.objects.filter(pk=cablepath.pk).update(path=path, _nodes=nodes)
        cablepath.refresh_from_db()
        return cablepath

    # Healthy paths

    def test_clean_path_has_no_issues(self):
        _, _, cablepath = self._build_simple_path()
        self.assertEqual(validate_cablepath(cablepath), [])
        self.assertEqual(validate_cablepaths(), [])

    # Broken references

    def test_broken_reference_dangling_termination(self):
        _, _, cablepath = self._build_simple_path()
        interface_ct = ContentType.objects.get_for_model(Interface).pk
        bogus = f'{interface_ct}:99999999'
        path = list(cablepath.path)
        path[-1] = [bogus]
        self._corrupt(cablepath, path)

        broken = [i for i in validate_cablepath(cablepath) if i.type == CablePathIssueType.BROKEN_REFERENCE]
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0].details['node'], bogus)
        self.assertFalse(broken[0].details['is_cable'])
        self.assertEqual(broken[0].severity, 'error')

    def test_broken_reference_dangling_cable(self):
        _, _, cablepath = self._build_simple_path()
        cable_ct = ContentType.objects.get_for_model(Cable).pk
        bogus = f'{cable_ct}:99999999'
        path = list(cablepath.path)
        path[1] = [bogus]
        self._corrupt(cablepath, path)

        broken = [i for i in validate_cablepath(cablepath) if i.type == CablePathIssueType.BROKEN_REFERENCE]
        self.assertEqual(len(broken), 1)
        self.assertTrue(broken[0].details['is_cable'])

    # Loops

    def test_loop(self):
        interface_a, _, cablepath = self._build_simple_path()
        origin_node = object_to_path_node(interface_a)
        path = list(cablepath.path)
        path[-1] = [origin_node]  # destination loops back to the origin
        self._corrupt(cablepath, path)

        loops = [i for i in validate_cablepath(cablepath) if i.type == CablePathIssueType.LOOP]
        self.assertEqual(len(loops), 1)
        self.assertIn(origin_node, loops[0].details['duplicated'])

    # _nodes desync

    def test_nodes_desync(self):
        _, _, cablepath = self._build_simple_path()
        CablePath.objects.filter(pk=cablepath.pk).update(_nodes=[])
        cablepath.refresh_from_db()

        issues = validate_cablepath(cablepath)
        self.assertTrue(any(i.type == CablePathIssueType.NODES_DESYNC for i in issues))

    # Termination mismatches

    def test_termination_mismatch_domain(self):
        power_port = PowerPort.objects.create(device=self.device, name='pp-m')
        interface = Interface.objects.create(device=self.device, name='if-m')
        # A real, legal cable provides an existing mid-span node so only the mismatch fires.
        cable_a = Interface.objects.create(device=self.device, name='if-cab-a')
        cable_b = Interface.objects.create(device=self.device, name='if-cab-b')
        cable = Cable(a_terminations=[cable_a], b_terminations=[cable_b])
        cable.save()

        cablepath = CablePath.objects.create(
            path=[
                [object_to_path_node(power_port)],
                [object_to_path_node(cable)],
                [object_to_path_node(interface)],
            ],
            is_complete=True,
        )

        mismatch = [i for i in cablepath.validate_integrity() if i.type == CablePathIssueType.TERMINATION_MISMATCH]
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0].details['reason'], 'domain_mismatch')
        self.assertEqual(mismatch[0].details['origin_domain'], 'power')
        self.assertEqual(mismatch[0].details['destination_domain'], 'data')

    def test_termination_mismatch_illegal_terminal(self):
        _, _, cablepath = self._build_simple_path()
        other_a = Interface.objects.create(device=self.device, name='oa')
        other_b = Interface.objects.create(device=self.device, name='ob')
        other_cable = Cable(a_terminations=[other_a], b_terminations=[other_b])
        other_cable.save()

        path = list(cablepath.path)
        path[-1] = [object_to_path_node(other_cable)]  # path ends on a cable (not a valid terminus)
        self._corrupt(cablepath, path)

        mismatch = [i for i in validate_cablepath(cablepath) if i.type == CablePathIssueType.TERMINATION_MISMATCH]
        self.assertEqual(len(mismatch), 1)
        self.assertEqual(mismatch[0].details['reason'], 'illegal_terminal_type')

    def test_terminal_and_domain_classification(self):
        # Valid terminals
        for model in (Interface, PowerPort, CircuitTermination, ProviderNetwork):
            self.assertTrue(_is_terminal_model(model), msg=model.__name__)
        # Invalid terminals (mid-span or not a model at all)
        for model in (Cable, FrontPort, RearPort, None):
            self.assertFalse(_is_terminal_model(model), msg=getattr(model, '__name__', 'None'))
        # Domains
        self.assertEqual(_domain_of('interface'), 'data')
        self.assertEqual(_domain_of('circuittermination'), 'data')
        self.assertEqual(_domain_of('providernetwork'), 'data')
        self.assertEqual(_domain_of('consoleport'), 'console')
        self.assertEqual(_domain_of('powerport'), 'power')

    def test_domains_consistent_with_compatible_termination_types(self):
        """
        Every non-pass-through termination type and all of its compatible peers (ignoring the domain-agnostic
        pass-through ports) must belong to a single connection domain. Guards against drift in the hand-maintained
        domain sets vs. NetBox's COMPATIBLE_TERMINATION_TYPES.
        """
        pass_through = {'frontport', 'rearport'}
        for key, compatible in COMPATIBLE_TERMINATION_TYPES.items():
            if key in pass_through:
                continue
            key_domain = _domain_of(key)
            for other in compatible:
                if other in pass_through:
                    continue
                self.assertEqual(_domain_of(other), key_domain, msg=f'{key} <-> {other}')

    # Model method

    def test_validate_integrity_model_method(self):
        _, _, cablepath = self._build_simple_path()
        CablePath.objects.filter(pk=cablepath.pk).update(_nodes=[])
        cablepath.refresh_from_db()
        self.assertTrue(cablepath.validate_integrity())
        self.assertEqual(
            [i.type for i in cablepath.validate_integrity()],
            [i.type for i in validate_cablepath(cablepath)],
        )

    # Batch validation

    def test_validate_cablepaths_batch(self):
        _, _, cablepath1 = self._build_simple_path(suffix='1')
        _, _, cablepath2 = self._build_simple_path(suffix='2')

        # Corrupt cablepath1 with a loop and cablepath2 with a desync
        path1 = list(cablepath1.path)
        path1[-1] = [path1[0][0]]
        self._corrupt(cablepath1, path1)
        CablePath.objects.filter(pk=cablepath2.pk).update(_nodes=[])

        issues = validate_cablepaths()
        path_ids = {i.path_id for i in issues}
        self.assertIn(cablepath1.pk, path_ids)
        self.assertIn(cablepath2.pk, path_ids)
        issue_types = {i.type for i in issues}
        self.assertIn(CablePathIssueType.LOOP, issue_types)
        self.assertIn(CablePathIssueType.NODES_DESYNC, issue_types)

    # Django system check

    def test_system_check_reports_warnings(self):
        _, _, cablepath = self._build_simple_path()
        path = list(cablepath.path)
        path[-1] = [path[0][0]]  # loop
        self._corrupt(cablepath, path)

        warnings = check_cablepath_integrity(None)
        self.assertTrue(warnings)
        self.assertIn('dcim.W002', {w.id for w in warnings})  # loop
        self.assertTrue(any(str(cablepath.pk) in (w.hint or '') for w in warnings))

    def test_system_check_clean(self):
        self._build_simple_path()  # healthy path only
        self.assertEqual(check_cablepath_integrity(None), [])

    # Management command

    def test_management_command_clean(self):
        self._build_simple_path()
        out = io.StringIO()
        call_command('cablepath_integrity', stdout=out)
        self.assertIn('passed integrity validation', out.getvalue())

    def test_management_command_reports_issues(self):
        _, _, cablepath = self._build_simple_path()
        path = list(cablepath.path)
        path[-1] = [path[0][0]]  # loop
        self._corrupt(cablepath, path)

        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            call_command('cablepath_integrity', stdout=out)
        self.assertEqual(cm.exception.code, 1)
        self.assertIn('loop', out.getvalue())


class CablePathValidationAPITestCase(APITestCase):
    """
    Test the cable-path-validation REST endpoints.
    """
    user_permissions = ()

    @classmethod
    def setUpTestData(cls):
        manufacturer = Manufacturer.objects.create(name='Generic', slug='generic')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Test Device')
        role = DeviceRole.objects.create(name='Device Role', slug='device-role')
        site = Site.objects.create(name='Site', slug='site')
        device = Device.objects.create(site=site, device_type=device_type, role=role, name='Test Device')

        interface_a = Interface.objects.create(device=device, name='if-a')
        interface_b = Interface.objects.create(device=device, name='if-b')
        cable = Cable(a_terminations=[interface_a], b_terminations=[interface_b])
        cable.save()
        interface_a.refresh_from_db()

        # Corrupt the forward path with a loop; keep the reverse path healthy.
        cls.corrupt_path = CablePath.objects.get(pk=interface_a._path_id)
        path = list(cls.corrupt_path.path)
        path[-1] = [path[0][0]]
        nodes = list(itertools.chain.from_iterable(path))
        CablePath.objects.filter(pk=cls.corrupt_path.pk).update(path=path, _nodes=nodes)
        cls.corrupt_path.refresh_from_db()
        cls.healthy_path = CablePath.objects.exclude(pk=cls.corrupt_path.pk).first()

    def test_list_authenticated(self):
        url = reverse('dcim-api:cablepath-validation-list')
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(CablePathIssueType.LOOP, {item['type'] for item in response.json()})

    def test_list_filter_by_type(self):
        url = reverse('dcim-api:cablepath-validation-list')
        response = self.client.get(f'{url}?type={CablePathIssueType.LOOP}', **self.header)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data)
        self.assertTrue(all(item['type'] == CablePathIssueType.LOOP for item in data))

    def test_retrieve_corrupt_path(self):
        url = reverse('dcim-api:cablepath-validation-detail', kwargs={'pk': self.corrupt_path.pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data['is_valid'])
        self.assertTrue(data['issues'])

    def test_retrieve_healthy_path(self):
        url = reverse('dcim-api:cablepath-validation-detail', kwargs={'pk': self.healthy_path.pk})
        response = self.client.get(url, **self.header)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data['is_valid'])
        self.assertEqual(data['issues'], [])

    @override_settings(LOGIN_REQUIRED=True)
    def test_list_anonymous_forbidden(self):
        url = reverse('dcim-api:cablepath-validation-list')
        response = self.client.get(url)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
