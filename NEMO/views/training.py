from re import search
from urllib.parse import urljoin

import json
import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import transaction
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import render, get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from django.views.decorators.http import require_GET, require_POST

from NEMO.models import User, Tool, TrainingAvailability, TrainingSession, Project, MembershipHistory, ProbationaryQualifications

@staff_member_required(login_url=None)
@require_GET
def training(request):
	""" Present a web page to allow staff to charge training and qualify users on particular tools. """
	users = User.objects.filter(is_active=True).exclude(id=request.user.id)
	tools = Tool.objects.filter(visible=True)
	return render(request, 'training/training.html', {'users': users, 'tools': tools, 'charge_types': TrainingSession.Type.Choices})


@staff_member_required(login_url=None)
@require_GET
def training_entry(request):
	entry_number = int(request.GET['entry_number'])
	return render(request, 'training/training_entry.html', {'entry_number': entry_number, 'charge_types': TrainingSession.Type.Choices})


def is_valid_field(field):
	return search("^(chosen_user|chosen_tool|chosen_project|duration|charge_type|qualify)__[0-9]+$", field) is not None


@staff_member_required(login_url=None)
@require_POST
def charge_training(request):
	try:
		charges = {}
		for key, value in request.POST.items():
			if is_valid_field(key):
				attribute, separator, index = key.partition("__")
				index = int(index)
				if index not in charges:
					charges[index] = TrainingSession()
					charges[index].trainer = request.user
				if attribute == "chosen_user":
					charges[index].trainee = User.objects.get(id=value)
				if attribute == "chosen_tool":
					charges[index].tool = Tool.objects.get(id=value)
				if attribute == "chosen_project":
					charges[index].project = Project.objects.get(id=value)
				if attribute == "duration":
					charges[index].duration = int(value)
				if attribute == "charge_type":
					charges[index].type = int(value)
				if attribute == "qualify":
					charges[index].qualified = (value == "on")
		for c in charges.values():
			c.full_clean()
	except Exception:
		return HttpResponseBadRequest('An error occurred while processing the training charges. None of the charges were committed to the database. Please review the form for errors and omissions then submit the form again.')
	else:
		for c in charges.values():
			if c.qualified:
				qualify(c.trainer, c.trainee, c.tool)
			c.save()
		dictionary = {
			'title': 'Success!',
			'content': 'Training charges were successfully saved.',
			'redirect': '/',
		}
		return render(request, 'display_success_and_redirect.html', dictionary)


def qualify(authorizer, user, tool):

	# Check if the user is already qualified (not disabled)
	if ProbationaryQualifications.objects.filter(user=user, tool=tool, disabled=False).exists():
		return

	# If a disabled record exists, re-enable it; otherwise, create a new one
	pq, created = ProbationaryQualifications.objects.get_or_create(user=user, tool=tool)
	pq.disabled = False
	pq.qualification_date = timezone.now()
	pq.save()

	entry = MembershipHistory()
	entry.authorizer = authorizer
	entry.parent_content_object = tool
	entry.child_content_object = user
	entry.action = entry.Action.ADDED
	entry.save()

	if tool.grant_physical_access_level_upon_qualification:
		if tool.grant_physical_access_level_upon_qualification not in user.physical_access_levels.all():
			user.physical_access_levels.add(tool.grant_physical_access_level_upon_qualification)
			entry = MembershipHistory()
			entry.authorizer = authorizer
			entry.parent_content_object = tool.grant_physical_access_level_upon_qualification
			entry.child_content_object = user
			entry.action = entry.Action.ADDED
			entry.save()

	if settings.IDENTITY_SERVICE['available']:
		if tool.grant_badge_reader_access_upon_qualification:
			parameters = {
				'username': user.username,
				'domain': user.domain,
				'requested_area': tool.grant_badge_reader_access_upon_qualification,
			}
			requests.put(urljoin(settings.IDENTITY_SERVICE['url'], '/add/'), data=parameters, timeout=3)


@staff_member_required(login_url=None)
@require_GET
def training_availability(request):
	tools = Tool.objects.filter(visible=True).order_by("name")

	tool = None
	tool_id = request.GET.get("tool")
	if tool_id:
		tool = get_object_or_404(Tool, id=tool_id, visible=True)

	slots = []
	if tool:
		schedule = TrainingAvailability.objects.filter(
			staff=request.user,
			tool=tool,
		).order_by("weekday", "start_time")

		slots = [
			{
				"id": item.id,
				"weekday": item.weekday,
				"start": item.start_time.strftime("%H:%M"),
				"end": item.end_time.strftime("%H:%M"),
			}
			for item in schedule
		]

	first = schedule.first() if tool else None
	return render(request, "training/training_availability.html", {
		"tools": tools,
		"selected_tool": tool,
		"existing_slots": json.dumps(slots),
		"start_date": first.start_date if first else None,
		"end_date": first.end_date if first else None,
	})

@staff_member_required(login_url=None)
@require_POST
def save_training_availability(request):
	tool = get_object_or_404(Tool, id=request.POST.get("tool"), visible=True)
	start_date = parse_date(request.POST.get("start_date") or "")
	end_date = parse_date(request.POST.get("end_date") or "")
	invalid_date = ("start_date" in request.POST and request.POST["start_date"] and not start_date) or (
		"end_date" in request.POST and request.POST["end_date"] and not end_date
	)

	if invalid_date:
		messages.error(request, "Enter valid start and end dates.")
		return HttpResponseRedirect(f"{request.path}?tool={tool.id}")
	if start_date and end_date and end_date < start_date:
		messages.error(request, "The end date must not precede the start date.")
		return HttpResponseRedirect(f"{request.path}?tool={tool.id}")

	try:
		slots = json.loads(request.POST.get("slots", "[]"))
	except json.JSONDecodeError:
		slots = None

	if not isinstance(slots, list):
		messages.error(request, "The submitted schedule was invalid.")
		return HttpResponseRedirect(f"{request.path}?tool={tool.id}")

	records = []
	for slot in slots:
		try:
			weekday = int(slot["weekday"])
			start_time = parse_time(slot["start"])
			end_time = parse_time(slot["end"])
		except (KeyError, TypeError, ValueError):
			messages.error(request, "The submitted schedule was invalid.")
			return HttpResponseRedirect(f"{request.path}?tool={tool.id}")

		if weekday not in range(7) or not start_time or not end_time or end_time <= start_time:
			messages.error(request, "Availability must contain valid, non-empty time ranges.")
			return HttpResponseRedirect(f"{request.path}?tool={tool.id}")

		for existing in records:
			if existing.weekday == weekday and (
				start_time < existing.end_time and end_time > existing.start_time
			):
				messages.error(request, "Availability times must not overlap.")
				return HttpResponseRedirect(f"{request.path}?tool={tool.id}")

		records.append(TrainingAvailability(
			staff=request.user,
			tool=tool,
			weekday=weekday,
			start_time=start_time,
			end_time=end_time,
			start_date=start_date,
			end_date=end_date,
		))

	with transaction.atomic():
		TrainingAvailability.objects.filter(staff=request.user, tool=tool).delete()
		TrainingAvailability.objects.bulk_create(records)

	messages.success(request, "Training availability was saved.")
	return HttpResponseRedirect(f"{request.path}?tool={tool.id}")