# Copyright (c) 2026, Gurukrupa Exports and contributors
# For license information, please see license.txt

"""Skill Gap Assessment: one record per employee per assessment.

Fields follow HR's common format (Employee_Skill_Assessment_Common_Format, DocType_Schema_Blueprint),
so the "Employee_Assessment_Upload" sheet can be imported as it is with Data Import.

On every save / import row:
- The LMS User is found from Employee, and Employee Name / ID / Department / Designation are fetched
  from HRMS for that user (the same lms_des_dept API the Course Assignment Rule uses)
- Max fills from the Employee Level, and % / totals / aggregate are calculated where left blank
- Risk Factor, proficiency, gap and severity are filled from Aggregate % where left blank
- LMS Courses rows are built from two sources:
    Subtopic rows: each LMS Subtopics line, matched to a course by title (then by skill tag).
                   Enrolled when the Risk Factor is low (Red Alert / High Risk / Moderate Risk).
    Skill rows:    each skill in the Skills table, against every course tagged with that skill
                   (LMS Course > Course Skills). Enrolled when the employee's rating is below the
                   rating the course needs: the same rule as validate_enrolled_course_skills.
- Every row marked Pending is enrolled for the LMS User; Reason says why a row was or wasn't.
"""

import re

import frappe
import requests
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, formatdate

# Sections: <key>_score, <key>_max and <key>_pct fields (names from HR's blueprint).
SECTIONS = ("tech", "behav", "lead", "eq", "iq", "conc", "situation", "psychometric")

# Max marks per section for each level, from HR's sheets. Used when Max is left blank.
MAX_MARKS = {
	"Staff": {"tech": 40, "behav": 40, "eq": 10, "iq": 10, "conc": 15},
	"Manager": {"tech": 40, "behav": 20, "lead": 20, "eq": 10, "iq": 10, "conc": 15},
	"Executive Level Senior": {
		"tech": 5,
		"behav": 25,
		"lead": 25,
		"eq": 15,
		"iq": 15,
		"situation": 15,
		"psychometric": 25,
	},
}

# Aggregate % bands (same ranges as HR's sheet formulas), using the common format's Risk Factor options.
# (upper bound inclusive, risk factor, current proficiency, skill gap, gap severity)
BANDS = (
	(60, "Red Alert", 1, "Yes", "More Critical"),
	(70, "High Risk", 2, "Yes", "Critical"),
	(80, "Moderate Risk", 3, "No", "Major"),
	(90, "Low Risk", 4, "No", "Minor"),
	(100, "Low Risk", 5, "No", "Minor"),
)

# Risk factors whose LMS Subtopics get enrolled (Aggregate % of 80 or below). Confirm with HR.
ENROLL_FOR_RISK = ("Red Alert", "High Risk", "Moderate Risk")

DONE = ("Enrolled", "Already Enrolled")
# Rows that count towards the LMS Enrollment Status (everything except Skipped).
NEEDED = DONE + ("Pending", "Failed", "Course Not Found")

# HRMS site that owns Employee / Department / Designation (same server as SKILLS_GRADE_API in
# api/course_assignment.py). Set "hrms_base_url" in site_config.json to override.
DEFAULT_HRMS_BASE_URL = "https://gkexport.frappe.cloud"

# Custom table on LMS Course listing the skills a course teaches (and the rating it needs).
COURSE_SKILLS_FIELD = "custom_course_skills"

EMPLOYEE_FIELDS = ("employee_name", "employee_id", "department", "designation")


def get_band(aggregate):
	"""Return (risk factor, current proficiency, skill gap, gap severity) for an Aggregate %."""
	aggregate = flt(aggregate)
	for upper, risk, proficiency, gap, severity in BANDS:
		if aggregate <= upper:
			return risk, proficiency, gap, severity
	return BANDS[-1][1:]


def split_lines(text):
	"""Split a multi-line Excel cell into clean items (drops bullets, stray quotes and blank lines)."""
	items = []
	for line in (text or "").splitlines():
		line = re.sub(r"^[\s\"•\-\*•]+", "", line)
		line = line.rstrip().rstrip('"').strip()
		if line:
			items.append(line)
	return items


def normalize(text):
	return (text or "").strip().lower()


def get_skill_name(row):
	# api/course_assignment.py reads the skill from any of these field names
	return str(row.get("skills") or row.get("skill") or row.get("skill_name") or "").strip()


class SkillGapAssessment(Document):
	def validate(self):
		self.set_lms_user()
		self.validate_duplicate()
		self.set_scores()
		self.validate_ranges()
		self.set_employee_details()
		self.set_gap_fields()
		self.set_lms_courses()
		self.enrollment_status = get_enrollment_status(self.lms_courses)

	def on_update(self):
		# Runs after every save, including each row of a Data Import.
		# Rows already enrolled are kept, so saving again only retries what's left.
		self.enroll_in_lms()

	# ------------------------------------------------------------------ employee

	def set_lms_user(self):
		"""Find the LMS User from Employee: a login/email, or a unique full name."""
		if not self.user_id:
			self.user_id = find_lms_user(self.employee)

	def validate_duplicate(self):
		existing = frappe.db.exists(
			"Skill Gap Assessment",
			{
				"employee": self.employee,
				"employee_level": self.employee_level,
				"assessment_date": self.assessment_date,
				"name": ["!=", self.name],
			},
		)
		if existing:
			frappe.throw(
				_("{0} already has assessment {1} for {2} on {3}.").format(
					frappe.bold(self.employee),
					frappe.get_desk_link("Skill Gap Assessment", existing),
					self.employee_level,
					formatdate(self.assessment_date),
				)
			)

	def set_employee_details(self):
		"""Fetch Employee Name, ID, Department and Designation for the LMS User.

		Blank fields are filled. If the LMS User was changed on a saved record, all four are
		replaced, because they belonged to the previous user."""
		if not self.user_id:
			return
		user_changed = not self.is_new() and self.has_value_changed("user_id")
		if not user_changed and all(self.get(field) for field in EMPLOYEE_FIELDS):
			return
		details = get_employee_details_for_user(self.user_id)
		for field in EMPLOYEE_FIELDS:
			if user_changed:
				self.set(field, details.get(field) or "")
			elif not self.get(field):
				self.set(field, details.get(field) or "")

	# ------------------------------------------------------------------ scores

	def set_scores(self):
		"""Max from the level, % per section, total, overall % and aggregate % (each only if blank)."""
		defaults = MAX_MARKS.get(self.employee_level, {})
		active_pcts, total = [], 0
		for key in SECTIONS:
			max_marks = flt(self.get(f"{key}_max")) or flt(defaults.get(key))
			if max_marks:
				self.set(f"{key}_max", max_marks)
			score = flt(self.get(f"{key}_score"))
			label = self.meta.get_label(f"{key}_score")
			if score < 0:
				frappe.throw(_("{0} can't be negative.").format(frappe.bold(label)))
			if max_marks and score > max_marks:
				frappe.throw(
					_("{0} ({1}) can't be more than {2} ({3}).").format(
						frappe.bold(label), score, frappe.bold(self.meta.get_label(f"{key}_max")), max_marks
					)
				)
			if not max_marks:
				continue
			if not flt(self.get(f"{key}_pct")):
				self.set(f"{key}_pct", round(score / max_marks * 100, 2))
			active_pcts.append(flt(self.get(f"{key}_pct")))
			total += score

		if not flt(self.total_marks) and total:
			self.total_marks = round(total, 2)
		if not flt(self.total_max_marks):
			self.total_max_marks = 100
		if not flt(self.overall_percentage):
			self.overall_percentage = round(flt(self.total_marks) / flt(self.total_max_marks) * 100, 2)
		if not flt(self.aggregate_percentage):
			if not active_pcts:
				frappe.throw(_("Fill in the section scores or the Aggregate %."))
			self.aggregate_percentage = round(sum(active_pcts) / len(active_pcts), 2)

	def validate_ranges(self):
		for fieldname in [f"{key}_pct" for key in SECTIONS] + ["aggregate_percentage"]:
			value = flt(self.get(fieldname))
			if value < 0 or value > 100:
				frappe.throw(
					_("{0} must be between 0 and 100, not {1}.").format(
						frappe.bold(self.meta.get_label(fieldname)), value
					)
				)
		for fieldname in ("required_proficiency", "current_proficiency"):
			value = cint(self.get(fieldname))
			if value and not 1 <= value <= 5:
				frappe.throw(
					_("{0} must be between 1 and 5, not {1}.").format(
						frappe.bold(self.meta.get_label(fieldname)), value
					)
				)

	def set_gap_fields(self):
		"""Fill Risk Factor, proficiency, gap and severity from Aggregate % when left blank."""
		risk, proficiency, gap, severity = get_band(self.aggregate_percentage)
		if not self.risk_factor:
			self.risk_factor = risk
		if not cint(self.current_proficiency):
			self.current_proficiency = proficiency
		if not self.skill_gap_identified:
			self.skill_gap_identified = gap
		if not self.gap_severity:
			self.gap_severity = severity

	# ------------------------------------------------------------------ LMS courses

	def low_score(self):
		return self.risk_factor in ENROLL_FOR_RISK

	def set_lms_courses(self):
		"""Rebuild the LMS Courses rows from the LMS Subtopics lines and the Skills table."""
		subtopics = self.get_subtopic_pairs()
		skills = self.get_skills()
		if not subtopics and not skills:
			for row in self.lms_courses:  # nothing to build from: keep rows added by hand
				self.set_manual_row(row)
			return

		finder = CourseFinder()
		old = {row_key(d): d for d in self.lms_courses}
		rows = [self.subtopic_row(subtopic, category, finder, old) for subtopic, category in subtopics]
		for skill, rating in skills:
			rows += self.skill_rows(skill, rating, finder, old)

		self.set("lms_courses", [])
		for row in rows:
			self.append("lms_courses", row)

	def get_subtopic_pairs(self):
		subtopics = split_lines(self.lms_subtopics)
		categories = split_lines(self.lms_categories)
		if subtopics and categories and len(categories) != len(subtopics):
			frappe.throw(
				_(
					"LMS Subtopics has {0} lines but LMS Categories has {1}. "
					"They must line up one to one."
				).format(len(subtopics), len(categories))
			)
		pairs, seen = [], set()
		for i, subtopic in enumerate(subtopics):
			if normalize(subtopic) not in seen:
				seen.add(normalize(subtopic))
				pairs.append((subtopic, categories[i] if categories else ""))
		return pairs

	def get_skills(self):
		"""(skill, employee's rating) from the Skills table, first row per skill."""
		rating = RatingField(self.meta.get_field("skills").options if self.meta.get_field("skills") else None)
		skills, seen = [], set()
		for row in self.get("skills") or []:
			skill = get_skill_name(row)
			if skill and normalize(skill) not in seen:
				seen.add(normalize(skill))
				skills.append((skill, rating.value(row)))
		return skills

	def subtopic_row(self, subtopic, category, finder, old):
		prev = old.get(("Subtopic", normalize(subtopic), None))
		course, matched_by = finder.find(subtopic, category)
		if prev and prev.lms_course and prev.lms_course != course:
			course, matched_by = prev.lms_course, "Manual"  # changed by hand, keep it

		row = {
			"source": "Subtopic",
			"lms_subtopic": subtopic,
			"lms_category": category,
			"training_type": (prev.training_type if prev else None) or "LMS Module",
			"lms_course": course,
			"matched_by": matched_by,
		}
		if prev and prev.status in DONE and prev.lms_course == course:
			row.update(status=prev.status, enrollment=prev.enrollment, reason=prev.reason)
		elif not self.low_score():
			row.update(status="Skipped", reason=_("{0}: no course needed").format(self.risk_factor))
		elif not course:
			row.update(status="Course Not Found", reason=_("No LMS course with this title or skill"))
		else:
			row.update(
				status="Pending",
				reason=_("Aggregate {0}% is {1}").format(flt(self.aggregate_percentage, 2), self.risk_factor),
			)
		return row

	def skill_rows(self, skill, rating, finder, old):
		tagged = finder.courses_for_skill(skill)
		if not tagged:
			return [
				{
					"source": "Skill",
					"lms_subtopic": skill,
					"lms_category": _("Skill"),
					"training_type": "LMS Course",
					"status": "Course Not Found",
					"reason": _("No LMS course is tagged with this skill"),
				}
			]

		rows = []
		for course, required in tagged:
			prev = old.get(("Skill", normalize(skill), course))
			row = {
				"source": "Skill",
				"lms_subtopic": skill,
				"lms_category": finder.category.get(course) or _("Skill"),
				"training_type": "LMS Course",
				"lms_course": course,
				"matched_by": "Course Skill",
			}
			needs, have = finder.rating.text(required), finder.rating.text(rating)
			if prev and prev.status in DONE:
				row.update(status=prev.status, enrollment=prev.enrollment, reason=prev.reason)
			elif not required:
				row.update(status="Pending", reason=_("Skill listed for improvement"))
			elif not rating:
				row.update(status="Pending", reason=_("No rating given; this course needs {0}").format(needs))
			elif rating < required:
				row.update(status="Pending", reason=_("Rating {0} is below the {1} this course needs").format(have, needs))
			else:
				row.update(status="Skipped", reason=_("Rating {0} already meets the {1} this course needs").format(have, needs))
			rows.append(row)
		return rows

	def set_manual_row(self, row):
		if row.status in DONE:
			return
		row.matched_by = row.matched_by or "Manual"
		if not self.low_score():
			row.status, row.reason = "Skipped", _("{0}: no course needed").format(self.risk_factor)
		elif not row.lms_course:
			row.status, row.reason = "Course Not Found", _("Pick the LMS Course")
		else:
			row.status, row.reason = "Pending", _("Added by hand")

	# ------------------------------------------------------------------ enrollment

	def enroll_in_lms(self):
		pending = [d for d in self.lms_courses if d.status == "Pending"]
		if pending:
			user = self.user_id
			if not user or not frappe.db.get_value("User", user, "enabled"):
				frappe.msgprint(
					_("No active LMS User for {0}, so no courses were enrolled. Pick the LMS User and save again.").format(
						frappe.bold(self.employee)
					),
					indicator="orange",
					alert=True,
				)
			else:
				for row in pending:
					enroll_row(self, row, user)
		self.db_set("enrollment_status", get_enrollment_status(self.lms_courses), update_modified=False)


def row_key(row):
	if row.get("source") == "Skill":
		return ("Skill", normalize(row.lms_subtopic), row.lms_course)
	return ("Subtopic", normalize(row.lms_subtopic), None)


def get_enrollment_status(rows):
	needed = [d.status for d in rows if d.status in NEEDED]
	if not needed:
		return "Not Required"
	done = sum(1 for status in needed if status in DONE)
	if done == len(needed):
		return "Enrolled"
	return "Partially Enrolled" if done else "Pending"


class RatingField:
	"""The rating column of a skills child table (Courses Skills).

	Frappe's Rating field stores 3 of 5 stars as 0.6. Values are compared in that form, so the
	employee's rating and the course's rating line up even if one was saved as whole stars."""

	def __init__(self, child_doctype):
		self.fieldname, self.stars = None, 0
		if not child_doctype:
			return
		meta = frappe.get_meta(child_doctype)
		df = None
		for name in ("rating", "required_rating", "skill_rating", "proficiency"):
			df = meta.get_field(name)
			if df:
				break
		if not df:
			df = next((d for d in meta.get("fields") or [] if d.fieldtype == "Rating"), None)
		if df:
			self.fieldname = df.fieldname
			self.stars = (cint(df.options) or 5) if df.fieldtype == "Rating" else 0

	def value(self, row):
		value = flt(row.get(self.fieldname)) if self.fieldname else 0
		if self.stars and value > 1:
			value = value / self.stars  # saved as whole stars
		return value

	def text(self, value):
		if self.stars:
			return f"{flt(value * self.stars, 1):g}/{self.stars}"
		return f"{flt(value, 2):g}"


class CourseFinder:
	"""LMS Courses by title and by skill tag (custom_course_skills), published courses first."""

	def __init__(self):
		courses = frappe.get_all(
			"LMS Course",
			fields=["name", "title", "category", "published"],
			order_by="published desc, creation asc",
		)
		self.published = {c.name: cint(c.published) for c in courses}
		self.category = {c.name: c.category for c in courses}
		self.by_title = {}
		for course in courses:
			self.by_title.setdefault(normalize(course.title), []).append(course)

		self.by_skill = {}  # skill -> [(course, required rating)]
		skills_field = frappe.get_meta("LMS Course").get_field(COURSE_SKILLS_FIELD)
		self.rating = RatingField(skills_field.options if skills_field else None)
		if skills_field and skills_field.options:
			rows = frappe.get_all(
				skills_field.options,
				filters={"parenttype": "LMS Course", "parentfield": COURSE_SKILLS_FIELD},
				fields=["*"],
				order_by="idx asc",
			)
			for row in rows:
				skill = get_skill_name(row)
				if not skill or row.parent not in self.published:
					continue
				tagged = self.by_skill.setdefault(normalize(skill), [])
				if row.parent not in [course for course, _required in tagged]:
					tagged.append((row.parent, self.rating.value(row)))

	def courses_for_skill(self, skill):
		tagged = self.by_skill.get(normalize(skill)) or []
		return sorted(tagged, key=lambda item: -self.published.get(item[0], 0))

	def find(self, subtopic, category=None):
		"""Course for an LMS Subtopic: exact title (same category preferred), then a skill tag."""
		key = normalize(subtopic)
		matches = self.by_title.get(key) or []
		if category:
			matches = [c for c in matches if normalize(c.category) == normalize(category)] or matches
		if matches:
			return matches[0].name, "Course Title"

		tagged = self.courses_for_skill(subtopic)
		if tagged:
			return tagged[0][0], "Course Skill"
		return None, None


# ---------------------------------------------------------------------- employee lookup


def find_lms_user(employee):
	"""LMS User for an Employee value: a User name/email, or a unique enabled full name."""
	employee = (employee or "").strip()
	if not employee:
		return None
	if frappe.db.exists("User", employee):
		return employee
	users = frappe.get_all("User", filters={"full_name": employee, "enabled": 1}, pluck="name", limit=2)
	return users[0] if len(users) == 1 else None


def get_hrms_employee(user):
	"""Call the HRMS lms_des_dept API (port 8001) for employee_id, employee_name, department and designation."""
	if not user:
		return {}
	base_url = (frappe.conf.get("hrms_base_url") or DEFAULT_HRMS_BASE_URL).rstrip("/")
	try:
		response = requests.get(f"{base_url}/api/method/lms_des_dept", params={"user_id": user}, timeout=10)
		response.raise_for_status()
		data = response.json().get("message") or {}
		if isinstance(data, list):
			data = data[0] if data else {}
		return data if isinstance(data, dict) else {}
	except Exception:
		frappe.log_error(
			title="Skill Gap Assessment: HRMS lookup failed",
			message=f"User: {user}\n\n{frappe.get_traceback()}",
		)
		return {}


def get_employee_details_for_user(user):
	data = get_hrms_employee(user)
	return {
		"employee_name": data.get("employee_name") or frappe.db.get_value("User", user, "full_name") or "",
		"employee_id": data.get("employee_id") or "",
		"department": data.get("department") or "",
		"designation": data.get("designation") or "",
		"found_in_hrms": bool(data),
	}


@frappe.whitelist()
def get_employee_details(user=None, employee=None):
	"""Form helper: picking the LMS User (or typing Employee) fills the employee details at once."""
	frappe.has_permission("Skill Gap Assessment", "read", throw=True)
	user = user or find_lms_user(employee)
	if not user:
		return {}
	details = get_employee_details_for_user(user)
	details["user_id"] = user
	return details


# ---------------------------------------------------------------------- enrollment


def enroll_row(assessment, row, user):
	# Same duplicate check as validate_enrolled_course_skills in api/course_assignment.py
	existing = frappe.db.get_value("LMS Enrollment", {"member": user, "course": row.lms_course}, "name")
	if existing:
		row.db_set({"status": "Already Enrolled", "enrollment": existing}, update_modified=False)
		return

	frappe.db.savepoint("skill_gap_enroll")
	try:
		enrollment = frappe.get_doc(
			{
				"doctype": "LMS Enrollment",
				"member": user,
				"course": row.lms_course,
				"member_type": "Student",
			}
		)
		# Unlike the login flow in course_assignment.py (where the employee enrolls themselves),
		# here HR's import enrolls someone else. Newer Frappe LMS versions only allow that for a
		# course's moderators/instructors, so the insert is marked as managed. Older versions ignore it.
		enrollment.flags.managed_by_caller = True
		enrollment.insert(ignore_permissions=True)
	except Exception:
		frappe.db.rollback(save_point="skill_gap_enroll")
		frappe.clear_last_message()
		frappe.log_error(
			title=f"Skill Gap LMS enrollment failed: {assessment.name}",
			message=f"Course: {row.lms_course}\nUser: {user}\n\n{frappe.get_traceback()}",
		)
		row.db_set("status", "Failed", update_modified=False)
		return

	row.db_set({"status": "Enrolled", "enrollment": enrollment.name}, update_modified=False)
