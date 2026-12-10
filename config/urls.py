"""
URL configuration for MoneyPlan project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.views.generic import RedirectView
from django.conf import settings
from django.conf.urls.static import static

from attachments.api_views import upload_booking_attachment
from oauth2_provider import urls as oauth2_urls

from mcp_server import oauth_views
from . import pwa

urlpatterns = [
    path('manifest.webmanifest', pwa.manifest, name='pwa_manifest'),
    path('sw.js', pwa.service_worker, name='pwa_service_worker'),
    # OAuth 2.1 authorization server for the MCP endpoint (MoneyPlan login).
    path('oauth/register/', oauth_views.register_client, name='mcp_oauth_register'),
    # Only the protocol endpoints; the toolkit's application-management UI stays off.
    path('oauth/', include((oauth2_urls.base_urlpatterns, 'oauth2_provider'), namespace='oauth2_provider')),
    path('.well-known/oauth-protected-resource', oauth_views.protected_resource_metadata),
    path('.well-known/oauth-protected-resource/mcp', oauth_views.protected_resource_metadata),
    path('.well-known/oauth-authorization-server', oauth_views.authorization_server_metadata),
    path('admin/', admin.site.urls),
    path('accounts/', include('django.contrib.auth.urls')),
    path('', RedirectView.as_view(pattern_name='dashboard:index', permanent=False)),
    path('dashboard/', include('dashboard.urls')),
    path('bookings/', include('bookings.urls')),
    path('kategorien/', include('bookings.category_urls')),
    path('alerts/', include('alerts.urls')),
    path('attachments/', include('attachments.urls')),
    path('aufgaben/', include('tasks.urls')),
    path('ki/', include('ai.urls')),
    path('zeiten/', include('timetracking.urls')),
    path('auslagen/', include('reimbursements.urls')),
    path('tags/', include('tags.urls')),
    # Token-authentifizierte API fuer Agenten (curl -F statt Base64-durch-den-Kontext).
    path('api/bookings/<int:booking_id>/attachment/', upload_booking_attachment,
         name='api_booking_attachment_upload'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
