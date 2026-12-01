import tempfile
import urllib.parse
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.signals import pre_delete
from django.http import HttpResponse
from django.test import Client, TransactionTestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from core.models import DataFile, DataSource, ObjectChange, ObjectType
from dcim import forms as dcim_forms
from dcim.choices import DeviceStatusChoices, InterfaceTypeChoices, SiteStatusChoices
from dcim.models import Device, DeviceRole, DeviceType, Interface, Manufacturer, Site, VirtualChassis
from extras.events import enqueue_event
from extras.models import ImageAttachment, JournalEntry
from extras.validators import CustomValidator
from ipam.choices import VLANStatusChoices
from ipam.models import VLAN, VLANGroup
from ipam.views import VLANGroupVLANsView
from netbox.choices import CSVDelimiterChoices, ImportFormatChoices, ImportMethodChoices
from netbox.constants import EMPTY_TABLE_TEXT
from netbox.search.backends import search_backend
from netbox.views import generic
from users.models import ObjectPermission, User
from utilities.exceptions import AbortRequest
from utilities.testing import TestCase, create_test_device
from utilities.views import get_action_url


class HomeViewTestCase(TestCase):

    def test_home(self):
        url = reverse('home')
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)


class BulkImportViewTabsTestCase(TestCase):
    """
    Verify which bulk import tab is rendered active.
    """

    def test_get_activates_direct_import(self):
        """An initial GET activates the Direct Import tab."""
        self.add_permissions('dcim.add_site')

        response = self.client.get(reverse('dcim:site_bulk_import'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="import-form"', content)
        self.assertIn('<div class="tab-pane show" id="upload-form"', content)

    def test_rejected_upload_activates_its_tab(self):
        """A rejected file upload activates the Upload File tab rather than the default."""
        self.add_permissions('dcim.add_site')
        upload_file = SimpleUploadedFile('sites.csv', b'no delimiters here', content_type='text/plain')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.UPLOAD,
            'upload_file': upload_file,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="upload-form"', content)
        self.assertIn('<div class="tab-pane show" id="import-form"', content)

    def test_rejected_json_upload_reports_on_the_upload_field(self):
        """A malformed JSON upload reports its parse error inside the Upload File tab."""
        self.add_permissions('dcim.add_site')
        upload_file = SimpleUploadedFile('sites.json', b'{', content_type='application/json')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.UPLOAD,
            'upload_file': upload_file,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="upload-form"', content)
        self.assertIn('id="id_upload_file_errors"', content)
        self.assertIn('Invalid JSON data', content)

    def test_rejected_json_data_file_reports_on_the_data_file_field(self):
        """A malformed JSON data file reports its parse error inside the Data File tab."""
        self.add_permissions('dcim.add_site')
        data_source = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///var/tmp/source1/'
        )
        data_file = DataFile.objects.create(
            source=data_source,
            path='sites.json',
            last_updated=timezone.now(),
            size=1,
            hash='442da078f0111cbdf42f21903724f6597c692535f55bdfbbea758a1ae99ad9e1',
            data=b'{'
        )

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': ImportMethodChoices.DATA_FILE,
            'data_source': data_source.pk,
            'data_file': data_file.pk,
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="datafile-form"', content)
        self.assertIn('id="id_data_file_errors"', content)
        self.assertIn('Invalid JSON data', content)

    def test_unknown_import_method_falls_back_to_direct(self):
        """An unrecognised import method leaves the Direct Import tab active."""
        self.add_permissions('dcim.add_site')

        response = self.client.post(reverse('dcim:site_bulk_import'), {
            'import_method': 'bogus',
            'format': ImportFormatChoices.AUTO,
            'csv_delimiter': CSVDelimiterChoices.AUTO,
        })

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('<div class="tab-pane show active" id="import-form"', content)


class BulkImportViewRelatedObjectPermissionsTestCase(TestCase):
    """
    Verify resolution of the permissions required to import related objects.
    """

    def test_public_model_defaults_to_add_permission(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'console-ports': dcim_forms.ConsolePortTemplateImportForm}

        self.assertEqual(
            TestImportView()._related_object_permissions,
            {'console-ports': ('dcim.add_consoleporttemplate',)}
        )

    def test_permission_may_be_a_string(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'port-mappings': dcim_forms.PortTemplateMappingImportForm}
            related_object_permissions = {'port-mappings': 'dcim.add_frontporttemplate'}

        self.assertEqual(
            TestImportView()._related_object_permissions,
            {'port-mappings': ('dcim.add_frontporttemplate',)}
        )

    def test_private_model_requires_declaration(self):
        class TestImportView(generic.BulkImportView):
            queryset = DeviceType.objects.all()
            related_object_forms = {'port-mappings': dcim_forms.PortTemplateMappingImportForm}

        with self.assertRaises(ImproperlyConfigured):
            TestImportView()


class BulkActionButtonsTestCase(TestCase):
    """
    Verify when list and child object views render their bulk action buttons.
    """

    @classmethod
    def setUpTestData(cls):
        cls.vlan_group = VLANGroup.objects.create(name='VLAN Group 1', slug='vlan-group-1')

    @tag('regression')  # Ref: #23240
    def test_object_list_without_bulk_actions(self):
        """A list view without bulk actions renders no bulk action container."""
        self.add_permissions('core.view_objectchange')

        response = self.client.get(reverse('core:objectchange_list'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    def test_object_list_with_bulk_actions(self):
        """A list view with a permitted bulk action renders the bulk action container and its button."""
        self.add_permissions('dcim.view_site', 'dcim.change_site')

        response = self.client.get(reverse('dcim:site_list'))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('data-sticky-when="selection"', content)
        self.assertIn('name="_edit"', content)

    @tag('regression')  # Ref: #23240
    def test_object_children_without_bulk_actions(self):
        """A child object view without permitted bulk actions renders no bulk action container."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.add_vlan')

        response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    def test_object_children_with_bulk_actions(self):
        """A child object view with a permitted bulk action renders the bulk action container and its button."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.change_vlan')

        response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('data-sticky-when="selection"', content)
        self.assertIn('name="_edit"', content)

    @tag('regression')  # Ref: #23240
    def test_object_children_without_child_model(self):
        """A child object view without a child model renders no bulk action container."""
        self.add_permissions('ipam.view_vlangroup', 'ipam.change_vlangroup')

        with patch.object(VLANGroupVLANsView, 'child_model', None):
            response = self.client.get(reverse('ipam:vlangroup_vlans', kwargs={'pk': self.vlan_group.pk}))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('data-sticky-when="selection"', content)

    @tag('regression')  # Ref: #23240
    def test_htmx_table_without_bulk_actions(self):
        """An HTMX table response without bulk actions carries no bulk action button update."""
        self.add_permissions('core.view_objectchange')

        response = self.client.get(reverse('core:objectchange_list'), headers={'HX-Request': 'true'})

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertNotIn('hx-swap-oob="outerHTML:.bulk-action-buttons"', content)

    def test_htmx_table_with_bulk_actions(self):
        """An HTMX table response with a permitted bulk action carries the bulk action button update."""
        self.add_permissions('dcim.view_site', 'dcim.change_site')

        response = self.client.get(reverse('dcim:site_list'), headers={'HX-Request': 'true'})

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('hx-swap-oob="outerHTML:.bulk-action-buttons"', content)
        self.assertIn('name="_edit"', content)


class SearchViewTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        sites = (
            Site(name='Site Alpha', slug='alpha', description='Red'),
            Site(name='Site Bravo', slug='bravo', description='Red'),
            Site(name='Site Charlie', slug='charlie', description='Green'),
            Site(name='Site Delta', slug='delta', description='Green'),
            Site(name='Site Echo', slug='echo', description='Blue'),
            Site(name='Site Foxtrot', slug='foxtrot', description='Blue'),
        )
        Site.objects.bulk_create(sites)
        search_backend.cache(sites)

    def test_search(self):
        url = reverse('search')
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)

    def test_search_query(self):
        url = reverse('search')
        params = {
            'q': 'red',
        }
        query = urllib.parse.urlencode(params)

        # Test without view permission
        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn(EMPTY_TABLE_TEXT, content)

        # Add view permissions & query again. Only matching objects should be listed
        self.add_permissions('dcim.view_site')
        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn('Site Alpha', content)
        self.assertIn('Site Bravo', content)
        self.assertNotIn('Site Charlie', content)
        self.assertNotIn('Site Delta', content)
        self.assertNotIn('Site Echo', content)
        self.assertNotIn('Site Foxtrot', content)

    def test_search_no_results(self):
        self.add_permissions('dcim.view_site')
        url = reverse('search')
        params = {
            'q': 'xxxxxxxxx',  # Matches nothing
        }
        query = urllib.parse.urlencode(params)

        response = self.client.get(f'{url}?{query}')
        self.assertHttpStatus(response, 200)
        content = str(response.content)
        self.assertIn(EMPTY_TABLE_TEXT, content)


class MediaViewTestCase(TestCase):

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Site 1', slug='site-1')
        ct = ContentType.objects.get_for_model(Site)
        cls.image_attachment = ImageAttachment.objects.create(
            object_type=ct,
            object_id=site.pk,
            name='Test Image',
            image='image-attachments/site_1_test.jpg',
            image_height=100,
            image_width=100,
        )

        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        cls.device_type = DeviceType.objects.create(
            model='Device Type 1',
            slug='device-type-1',
            manufacturer=manufacturer,
            front_image='devicetype-images/front.jpg',
        )

    def test_media_login_required(self):
        url = reverse('media', kwargs={'path': 'foo.txt'})
        response = Client().get(url)

        # Unauthenticated request should redirect to login page
        self.assertHttpStatus(response, 302)

    @override_settings(LOGIN_REQUIRED=False)
    def test_media_login_not_required(self):
        url = reverse('media', kwargs={'path': 'foo.txt'})
        response = Client().get(url)

        # Unauthenticated request should return a 404 (not found)
        self.assertHttpStatus(response, 404)


class ServeStaticInAppTestCase(TestCase):

    def test_static_served_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'probe.txt').write_text('ok', encoding='utf-8')
            with override_settings(SERVE_STATIC_IN_APP=True, STATIC_ROOT=tmp):
                response = Client().get('/static/probe.txt')
        self.assertHttpStatus(response, 200)
        self.assertEqual(response.content, b'ok')

    def test_static_not_served_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'probe.txt').write_text('ok', encoding='utf-8')
            with override_settings(SERVE_STATIC_IN_APP=False, STATIC_ROOT=tmp):
                response = Client().get('/static/probe.txt')
        self.assertHttpStatus(response, 404)
