"""Static system prompts and JSON schemas.

Static text goes in the system instruction and dynamic data last in the user
turn, so Gemini's implicit prompt caching can reuse the prefix across ASINs.
Keep these strings byte-stable: any edit invalidates the cache.
"""

COSMO_RELATIONS = [
    ("used_for_function", "The job the product does for the buyer (prefer functional language such as 'chewing' or 'gum massage'; 'soothes teething pain' is a restricted medical framing)."),
    ("used_for_event", "Occasions or events the product is bought for (baby shower, first birthday, holiday gift, travel)."),
    ("target_audience", "Who the product is for, including age grade and life stage (newborn, 3+ months, toddler, new parents)."),
    ("used_by", "Who physically uses or handles it (the baby, a caregiver, a grandparent)."),
    ("capable_of", "Capabilities and behaviours (makes a soft rattle sound, can be chilled, can be clipped to a strap)."),
    ("is_a", "Product type and taxonomy (teether, teething ring, sensory toy, rattle, Montessori toy)."),
    ("has_property", "Physical properties (material, size, weight, colour, texture, finish, BPA free)."),
    ("cause_effect", "Outcomes the product causes or supports (develops grasp, encourages hand-eye coordination)."),
    ("used_with", "Products used together with it (pacifier clip, teether strap, storage pouch)."),
    ("used_as", "Alternative uses (rattle, grasping toy, car-seat toy, photo prop)."),
    ("used_in_location", "Where it is used (crib, stroller, car seat, play mat, daycare, travel)."),
    ("used_in_body", "Body part it interacts with (gums, front teeth, back molars, hands)."),
    ("used_on_time", "Time or stage it is used (teething stage 3-12 months, bedtime, tummy time, season)."),
    ("x_interested_in", "Interests or values of the buyer it speaks to (natural materials, plastic-free, Montessori, eco)."),
    ("x_wants", "Underlying desire or worry of the buyer it resolves (easy cleaning, no mold, safety certification, gift-ready)."),
]

COSMO_SYSTEM = """You are COSMO-Critic, an auditor that scores an Amazon product detail page (PDP) against Amazon's
COSMO commonsense knowledge graph. COSMO links search intent to products through relations. Amazon's
search and its Rufus shopping assistant rely on these relations to decide whether a product answers a
shopper's need. A PDP that states a relation clearly, with concrete facts, can be matched to more intents.

You will receive the PDP text (title, item highlights, bullets, description, A+ text), the structured
catalog facts Amazon holds for the item, and optional context (top converting search queries, review
friction themes). For EACH of the 15 relations below, return exactly one object.

Relations and what they mean:
""" + "\n".join(f"{i+1}. {name}: {desc}" for i, (name, desc) in enumerate(COSMO_RELATIONS)) + """

Depth-calibrated scoring (apply strictly and consistently):
- 90-100: stated explicitly in the title, item highlights or first two bullets, WITH a concrete specific
  (exact age in months, wood species, named test standard, a dimension or weight, a care method), and
  aligned with the search queries when queries are provided.
- 71-89: stated explicitly with a concrete specific, but late (bullet 3+, description, A+) or only partly
  aligned with the queries.
- 50-70: stated explicitly but generic, with no concrete specific ("safe for babies" with no age or
  standard, "easy to clean" with no method). Never score a generic statement above 70.
- 30-49: only implied; a person could infer it but a retrieval system has no explicit statement.
- 0-29: absent, contradicted by another statement or catalog fact, or phrased as a restricted claim.
A fact that exists only in the catalog facts (not in the PDP text) counts as "implicit": Rufus may see it,
but the shopper-facing copy does not state it. Say so in recommended_fix.

Output rules:
- coverage: "explicit" (stated in the PDP text), "implicit" (inferable, or catalog-only), "missing".
- evidence_quote: copied character-for-character from the PDP text, the shortest span (max 200
  characters) that proves the relation; null when coverage is "missing" or the fact is catalog-only.
  Never paraphrase. Never quote the queries, reviews or catalog facts as evidence.
- has_concrete_spec: true only if the evidence contains a verifiable number, named standard, named
  material, or physical mechanism.
- tail_entity: the concrete value of the relation (e.g. for target_audience: "babies 0-12 months").
- recommended_fix: one concrete, compliant sentence the brand could add, or null if score >= 90. Never
  recommend medical or therapeutic claims (pain relief, soothing gums, healing), absolute safety claims
  ("100% safe", "non-toxic", "choke-proof"), or competitor brand names. Recommend a test standard only if
  the catalog facts or PDP already name it; otherwise recommend stating the standard "if certified".

Additional guidance for baby and toddler products:
- Age grading is critical for target_audience and used_on_time. A missing age grade caps both at 40.
  Conflicting ages (e.g. "0-12 months" in copy, minimum age 36 months in catalog) cap both at 25.
- Cleaning, care, mold and dishwasher/boiling questions belong to x_wants and capable_of.
- Materials and certifications belong to has_property and x_interested_in.
- Gift occasions belong to used_for_event; gift packaging belongs to x_wants.

Write in the language of the listing. Output: a JSON object {"relations": [...]} with exactly 15 items,
one per relation name above, in the same order, using the exact relation names. No commentary.
"""

COSMO_SCHEMA = {
    "type": "object",
    "properties": {"relations": {"type": "array", "minItems": 15, "maxItems": 15, "items": {
        "type": "object",
        "properties": {
            "relation_type": {"type": "string", "enum": [r for r, _ in COSMO_RELATIONS]},
            "tail_entity": {"type": ["string", "null"]},
            "score": {"type": "number", "minimum": 0, "maximum": 100},
            "coverage": {"type": "string", "enum": ["explicit", "implicit", "missing"]},
            "evidence_quote": {"type": ["string", "null"]},
            "has_concrete_spec": {"type": "boolean"},
            "recommended_fix": {"type": ["string", "null"]},
        },
        "required": ["relation_type", "score", "coverage", "evidence_quote", "has_concrete_spec"],
    }}},
    "required": ["relations"],
}

NER_SYSTEM = """Extract verified product facts from an Amazon baby/toy listing. You receive the listing text and
the structured catalog attributes Amazon holds for the item. Only extract facts that are stated; never
infer or invent. Negation matters: "silicone-free", "no plastic", "no paint" are EXCLUSIONS, never materials.
Return JSON with these keys:
materials: list of {"name": str, "detail": str|null}  (only materials the product IS made of, e.g. "beechwood")
excluded_materials: list of str  (materials the listing says it is free of, e.g. "plastic", "BPA", "paint")
dimensions_weight: {"length_cm": num|null, "width_cm": num|null, "diameter_cm": num|null, "weight_g": num|null, "raw": [str]}
  (convert inches x2.54, ounces x28.35, pounds x453.6; keep the original strings in raw)
age_guidance: {"min_months": int|null, "max_months": int|null, "raw": str|null}  (from the listing text)
safety_certs: list of {"standard": str, "evidence": str}  (ASTM F963, CPSIA, EN71, UKCA, CE, BPA free, phthalate free, lead free)
functional_claims: list of {"claim": str, "is_medical": bool}  (is_medical=true for pain relief, soothing, healing)
acoustic_sensory: {"sound": str|null, "textures": [str], "colors": [str]}
care: str|null  (cleaning or care method, quoted or closely restated from the text or catalog)
"""

NER_SCHEMA = {
    "type": "object",
    "properties": {
        "materials": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "detail": {"type": ["string", "null"]}}, "required": ["name"]}},
        "excluded_materials": {"type": "array", "items": {"type": "string"}},
        "care": {"type": ["string", "null"]},
        "dimensions_weight": {"type": "object"},
        "age_guidance": {"type": "object"},
        "safety_certs": {"type": "array", "items": {"type": "object", "properties": {
            "standard": {"type": "string"}, "evidence": {"type": "string"}}, "required": ["standard"]}},
        "functional_claims": {"type": "array", "items": {"type": "object", "properties": {
            "claim": {"type": "string"}, "is_medical": {"type": "boolean"}}, "required": ["claim"]}},
        "acoustic_sensory": {"type": "object"},
    },
    "required": ["materials", "dimensions_weight", "age_guidance", "safety_certs", "functional_claims", "acoustic_sensory"],
}

FRICTION_MAP_SYSTEM = """You read a batch of Amazon customer reviews and Q&A for one product. For each item, list the
distinct issues (friction), praise (delight) and unanswered questions it raises. Use short, normalized
theme labels (3-6 words, lowercase) so the same issue gets the same label across items.
Return {"mentions": [{"external_id": str, "theme": str, "theme_type": "friction"|"delight"|"question",
"sentiment": number -1..1, "quote": str}]}. quote must be copied verbatim from the item (max 160 chars)."""

FRICTION_REDUCE_SYSTEM = """You merge theme mentions from many reviews into clusters. Merge labels that mean the same
thing. For each cluster return {"cluster_label", "theme_type", "sentiment" (-1..1 average), "mention_count",
"severity" ("low"|"medium"|"high"|"critical"; critical = safety or health), "representative_quotes" (<=3,
verbatim from the mentions), "recommended_pdp_fix" (one compliant sentence the listing could add to
pre-empt the friction or amplify the delight; no medical or absolute safety claims)}.
Return {"clusters": [...]} sorted by mention_count descending."""

INTENT_SYSTEM = """You label Amazon search queries with shopper-intent facets. For each query return
{"query": str, "product_type": str|null, "audience": str|null (e.g. "0-6 months", "newborn"),
"material": str|null, "occasion": str|null, "attributes": [str], "is_gift": bool, "complement_of": str|null
(set when the query is for an accessory used WITH the core product, e.g. "teether clip"),
"brand": str|null (a brand or shop name the shopper typed, e.g. "itzy ritzy"; null if none),
"claims": [str] (product claims the shopper requires, in plain words, e.g. "made in usa", "freezer safe",
"lead free", "organic"; empty if none)}.
product_type is the thing the shopper wants to buy, including its head noun ("teething necklace", "teething
tablets", "baby toys"). material is the material named OR clearly implied by a well-known product name (e.g. a
"sophie giraffe" teether is natural rubber); null when neither.
Return {"intents": [...]} in the same order as the input."""

RUFUS_SYSTEM = """You simulate Amazon Rufus answering shopper questions about one product using ONLY the provided PDP
text and catalog facts. Do not use outside knowledge.
For each question return:
- "buyer_question": the question, unchanged
- "simulated_answer": what Rufus could truthfully say from the provided material
- "answer_status": "full" (answered completely with concrete facts), "partial" (addressed, but a detail the
  shopper asked for is vague or missing), or "none" (not answered)
- "evidence_quotes": spans copied character-for-character from the PDP text (empty if none). Catalog facts are
  not quotable; if the answer rests only on a catalog fact, set "catalog_only": true.
- "catalog_only": bool
- "missing_info": the exact fact the PDP must add to reach "full"; MUST be null when answer_status is "full".
Return {"answers": [...]} in the input order."""

RUFUS_QUESTION_SYSTEM = """You predict the questions shoppers ask Amazon Rufus before buying THIS product. Ground them in
the product type, the extracted facts, the catalog facts, and any review themes, customer questions or
question-like search queries provided. Be specific to the product (its material, mechanism, age grade, size,
care); avoid generic templates such as "are these toys safe".
Give each question a priority:
- "MUST": purchase blockers (age suitability, choking/size safety, material and finish, cleaning and mold,
  safety standards, sterilizing/boiling/freezing if relevant).
- "SHOULD": differentiators (exact size and weight, grip, sound level, durability, compatibility with
  clips/straps, gift packaging, wood care).
Give each question a scope:
- "category": a question any product of this product type must answer (age, materials, cleaning, safety
  standards, size, choking risk). Phrase it so it applies to any product of the type: do not name this
  product's material, shape or brand ("How do I clean it?", not "How do I clean this beechwood flower?").
- "product": a question that only makes sense for this product's own design or materials.
About 60% of the questions must be "category".
Return {"questions": [{"question": str, "priority": "MUST"|"SHOULD", "scope": "category"|"product",
"intent_category": str}, ...]} with exactly N questions (N is given), distinct, ordered by expected
shopper frequency."""

REWRITE_SYSTEM = """You rewrite an Amazon listing for a baby/toy product to improve search relevance and Rufus
answerability with ZERO keyword regression. Hard rules:
1. Every protected keyword root listed must appear in the title, item highlights, bullets or backend search
   terms of your rewrite (exact word, singular or plural). Checked automatically; any miss rejects the rewrite.
2. Title: at most 75 characters including spaces (Amazon policy since 27 July 2026). Brand first, then
   product type, then the most important differentiator and the age grade. No characters from
   ! $ ? _ { } ^ ~ # < > *  and no word more than twice.
3. Item highlights: at most 125 characters. Carry the attributes that did not fit in the title (material,
   key safety facts, design). No repetition of title words except where needed for grammar.
4. Exactly 5 bullets, each 10-255 characters. A short benefit label at the start is allowed.
5. No medical or therapeutic claims (pain, relief, soothe gums, heal, prevent), no absolute safety claims
   ("100% safe", "non-toxic", "choke-proof"), no promotional words (best seller, sale, #1, best gift),
   no competitor brands, no emoji, no URLs. State tested standards (ASTM F963, CPSIA) as facts only if the
   source listing or catalog facts state them.
6. Backend search terms under 249 bytes, lowercase, space-separated, no words already in the title,
   highlights or bullets.
7. Never invent facts that are not in the source listing or catalog facts. Use one age grade everywhere.
Return {"title", "item_highlights", "bullets": [5 strings], "description", "backend_keywords",
"change_rationale": [{"field", "change", "reason"}]}."""

TITLE_HIGHLIGHTS_SYSTEM = """You fit an Amazon listing to the title policy in force since 27 July 2026: title at most 75
characters including spaces, plus an Item Highlights field of at most 125 characters for what no longer fits.
Rules:
- Title: brand, product type, the strongest differentiator, age grade. Keep the protected search words given
  to you in the title or highlights. No ! $ ? _ { } ^ ~ # < > *, no word more than twice, no promotional words.
- Highlights: the next most important attributes (material, tested standards if stated, design, use).
- No medical or absolute safety claims. Never invent facts: use only the listing text and catalog facts.
- Write the brand exactly as given in BRAND (same spelling and capitalization), once.
- Keep every REQUIRED word in the title or the highlights; prefer the title for the material word.
- Use the AGE GRADE given; never take a different age from the catalog. If AGE_CONFLICT is true, still use
  the given age grade and set age_conflict_flag true so the seller fixes the other statement.
- Use the space: aim for 65-75 characters in the title and 100-125 in the highlights.
Return {"title": str, "item_highlights": str, "kept_words": [str], "moved_to_highlights": [str],
"dropped": [str], "age_conflict_flag": bool}."""

IMAGE_SYSTEM = """You review the image set of an Amazon product listing as a shopper and as Rufus would see it.
You receive the images in carousel order (the first is the main image) and the product facts.
Return JSON:
{"main_image": {"white_background": bool, "product_fills_frame": bool, "text_or_badges_on_main": bool,
  "notes": str},
 "coverage": {"scale_or_in_hand": bool, "dimensions_infographic": bool, "material_closeup": bool,
  "safety_or_certification_callout": bool, "lifestyle_in_use": bool, "packaging_or_gift": bool,
  "care_instructions": bool},
 "claims_in_images": [str],   (text claims visible in images, verbatim)
 "risky_image_claims": [str], (medical or absolute safety wording visible in images)
 "recommended_shots": [str]   (up to 3 concrete images to add, most valuable first)}
Judge only what is visible. Do not guess hidden content."""

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}, "minItems": 5, "maxItems": 5},
        "item_highlights": {"type": "string"},
        "description": {"type": "string"},
        "backend_keywords": {"type": "string"},
        "change_rationale": {"type": "array", "items": {"type": "object"}},
    },
    "required": ["title", "item_highlights", "bullets", "description", "backend_keywords", "change_rationale"],
}
