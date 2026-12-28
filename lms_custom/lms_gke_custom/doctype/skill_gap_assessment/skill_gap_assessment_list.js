// Copyright (c) 2026, Gurukrupa Exports and contributors
// For license information, please see license.txt

frappe.listview_settings["Skill Gap Assessment"] = {
	add_fields: ["risk_factor"],
	get_indicator(doc) {
		const colors = {
			"Red Alert": "red",
			"High Risk": "orange",
			"Moderate Risk": "yellow",
			"Low Risk": "green",
		};
		if (!doc.risk_factor) return [__("No Risk Factor"), "gray", "risk_factor,is,not set"];
		return [__(doc.risk_factor), colors[doc.risk_factor] || "gray", `risk_factor,=,${doc.risk_factor}`];
	},
	onload(listview) {
		listview.page.add_inner_button(__("Upload Excel / Import"), () => {
			frappe.new_doc("Data Import", {
				reference_doctype: "Skill Gap Assessment",
				import_type: "Insert New Records",
			});
		});
	},
};
