// Copyright (c) 2026, Gurukrupa Exports and contributors
// For license information, please see license.txt

// Same values as MAX_MARKS in skill_gap_assessment.py (the server re-checks on save).
const SGA_MAX_MARKS = {
	Staff: { tech: 40, behav: 40, eq: 10, iq: 10, conc: 15 },
	Manager: { tech: 40, behav: 20, lead: 20, eq: 10, iq: 10, conc: 15 },
	"Executive Level Senior": { tech: 5, behav: 25, lead: 25, eq: 15, iq: 15, situation: 15, psychometric: 25 },
};
const SGA_SECTIONS = [
	["tech", "Technical"],
	["behav", "Behavioural"],
	["lead", "Leadership"],
	["eq", "EQ"],
	["iq", "IQ"],
	["conc", "Conceptual"],
	["situation", "Situation"],
	["psychometric", "Psychometric"],
];

function sga_bar_color(pct) {
	if (pct <= 60) return "var(--red-500, #e03636)";
	if (pct <= 80) return "var(--orange-500, #f5a524)";
	return "var(--green-500, #30a46c)";
}

function sga_card(title, value, pct) {
	const has_pct = pct !== null && pct !== undefined;
	const pct_text = has_pct
		? `<span style="color: var(--text-muted); font-size: 12px;">${flt(pct, 1)}%</span>`
		: "";
	const bar = has_pct
		? `<div style="height: 4px; background: var(--gray-200, #ededed); border-radius: 2px; margin-top: 8px;">
				<div style="height: 4px; width: ${Math.min(flt(pct), 100)}%; background: ${sga_bar_color(flt(pct))}; border-radius: 2px;"></div>
			</div>`
		: "";
	return `<div style="border: 1px solid var(--border-color); border-radius: 8px; padding: 10px 12px; background: var(--card-bg);">
			<div style="color: var(--text-muted); font-size: 12px;">${title}</div>
			<div style="display: flex; justify-content: space-between; align-items: baseline; margin-top: 4px;">
				<span style="font-size: 16px; font-weight: 600; color: var(--text-color);">${value}</span>${pct_text}
			</div>${bar}
		</div>`;
}

function sga_render_cards(frm) {
	const field = frm.get_field("score_cards");
	if (!field) return;
	const cards = [];
	SGA_SECTIONS.forEach(([key, label]) => {
		const max = flt(frm.doc[`${key}_max`]);
		if (!max) return;
		const score = flt(frm.doc[`${key}_score`]);
		const pct = flt(frm.doc[`${key}_pct`]) || (score / max) * 100;
		cards.push(sga_card(__("{0} Score", [__(label)]), `${flt(score, 2)} / ${flt(max, 2)}`, pct));
	});
	if (!cards.length) {
		field.$wrapper.html(
			`<div style="color: var(--text-muted);">${__("Choose the Employee Level and fill in the scores under Score Details.")}</div>`
		);
		return;
	}
	if (frm.doc.total_marks || frm.doc.total_max_marks) {
		cards.push(
			sga_card(__("Total Marks Obtained"), `${flt(frm.doc.total_marks, 2)} / ${flt(frm.doc.total_max_marks, 2)}`, null)
		);
	}
	if (frm.doc.aggregate_percentage) {
		cards.push(sga_card(__("Overall Aggregate %"), `${flt(frm.doc.aggregate_percentage, 2)}%`, null));
	}
	field.$wrapper.html(
		`<div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 12px;">${cards.join("")}</div>`
	);
}

function sga_fill_max(frm) {
	const defaults = SGA_MAX_MARKS[frm.doc.employee_level] || {};
	SGA_SECTIONS.forEach(([key]) => {
		if (defaults[key] && !frm.doc[`${key}_max`]) {
			frm.set_value(`${key}_max`, defaults[key]);
		}
	});
}

function sga_calc_pct(frm, key) {
	const score = frm.doc[`${key}_score`];
	const max = frm.doc[`${key}_max`];
	if (max > 0 && score !== null && score !== undefined) {
		frm.set_value(`${key}_pct`, Math.round((score / max) * 10000) / 100);
	}
	sga_render_cards(frm);
}

const SGA_DETAILS_METHOD =
	"lms_custom.lms_gke_custom.doctype.skill_gap_assessment.skill_gap_assessment.get_employee_details";

// Picking the LMS User fetches Employee Name, ID, Department and Designation from HRMS right away
// (the server does the same on save and on import, so imported rows get them too).
function sga_fetch_employee_details(frm) {
	if (!frm.doc.user_id) return;
	frappe.call({ method: SGA_DETAILS_METHOD, args: { user: frm.doc.user_id } }).then((r) => {
		const d = r.message || {};
		frm.set_value({
			employee_name: d.employee_name || "",
			employee_id: d.employee_id || "",
			department: d.department || "",
			designation: d.designation || "",
		});
		if (!frm.doc.employee) {
			frm.set_value("employee", d.employee_name || frm.doc.user_id);
		}
		if (!d.found_in_hrms) {
			frappe.show_alert({
				message: __("No HRMS employee found for {0}. Fill Employee ID, Department and Designation by hand if needed.", [
					frm.doc.user_id,
				]),
				indicator: "orange",
			});
		}
	});
}

// Typing an email or full name in Employee finds the LMS User, which then fetches the details.
function sga_find_user(frm) {
	if (frm.doc.user_id || !frm.doc.employee) return;
	frappe.call({ method: SGA_DETAILS_METHOD, args: { employee: frm.doc.employee } }).then((r) => {
		if (r.message && r.message.user_id) {
			frm.set_value("user_id", r.message.user_id);
		}
	});
}

function sga_open_import() {
	frappe.new_doc("Data Import", {
		reference_doctype: "Skill Gap Assessment",
		import_type: "Insert New Records",
	});
}

const sga_handlers = {
	refresh(frm) {
		sga_render_cards(frm);
		frm.add_custom_button(__("Upload Excel / Import"), sga_open_import);
		if (frm.doc.user_id && !frm.is_new()) {
			frm.add_custom_button(
				__("LMS Enrollments"),
				() => frappe.set_route("List", "LMS Enrollment", { member: frm.doc.user_id }),
				__("View")
			);
		}
	},
	user_id: sga_fetch_employee_details,
	employee: sga_find_user,
	employee_level(frm) {
		sga_fill_max(frm);
		sga_render_cards(frm);
	},
	total_marks: sga_render_cards,
	total_max_marks: sga_render_cards,
	aggregate_percentage: sga_render_cards,
};
SGA_SECTIONS.forEach(([key]) => {
	sga_handlers[`${key}_score`] = (frm) => sga_calc_pct(frm, key);
	sga_handlers[`${key}_max`] = (frm) => sga_calc_pct(frm, key);
	sga_handlers[`${key}_pct`] = (frm) => sga_render_cards(frm);
});

frappe.ui.form.on("Skill Gap Assessment", sga_handlers);
