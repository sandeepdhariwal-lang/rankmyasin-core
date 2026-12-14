"""Static system prompts and JSON schemas.

Static text goes in the system instruction and dynamic data last in the user
turn, so Gemini's implicit prompt caching can reuse the prefix across ASINs.
Keep these strings byte-stable: any edit invalidates the cache.
"""

COSMO_RELATIONS = [
    ("used_for_function", "The job the product does for the buyer (e.g. 'soothe teething discomfort' is a medical framing; prefer 'chewing', 'gum massage' as functional language)."),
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
shopper's need. A PDP that states a relation clearly, in plain words, can be matched to more intents.

You will receive the PDP text (title, bullets, description, A+ text) and some context (top converting
search queries and review friction themes). For EACH of the 15 relations below, return exactly one object.

Relations and what they mean:
""" + "\n".join(f"{i+1}. {name}: {desc}" for i, (name, desc) in enumerate(COSMO_RELATIONS)) + """

Scoring rules (apply them strictly and consistently):
- score is 0-100 and measures how well the PDP expresses the relation for the shopper intents provided.
  90-100: stated explicitly, specifically, early (title or first two bullets) and matches top queries.
  70-89: stated explicitly but late, generic, or only partly aligned with the queries.
  40-69: only implied; a reader could infer it but a retrieval system may not.
  0-39: absent, contradicted, or stated only in a way that is non-compliant.
- coverage is "explicit" when the PDP states it in words, "implicit" when it can only be inferred,
  "missing" when it is absent.
- evidence_quote MUST be copied character-for-character from the PDP text. Copy the shortest span
  (at most 200 characters) that proves the relation. If coverage is "missing", evidence_quote is null.
  Never paraphrase inside evidence_quote. Never quote the queries or reviews as evidence.
- tail_entity is the concrete value of the relation (e.g. for target_audience: "babies 3+ months").
- recommended_fix is one concrete, compliant sentence the brand could add. Never recommend medical or
  therapeutic claims (pain relief, soothing gums, healing), absolute safety claims ("100% safe",
  "non-toxic"), or competitor brand names. Prefer stating tested standards (ASTM F963, CPSIA) and
  physical facts. If score >= 90, recommended_fix may be null.

Additional guidance for baby and toddler products:
- Age grading is critical for target_audience and used_on_time. A missing age grade caps both at 40.
- Cleaning and care instructions belong to x_wants (hygiene, mold, dishwasher) and capable_of.
- Materials and certifications belong to has_property and x_interested_in.
- Gift occasions belong to used_for_event; packaging belongs to x_wants when it is gift-ready.

Output: a JSON object {"relations": [...]} with exactly 15 items, one per relation name above, in the
same order, using the exact relation names. Do not add commentary outside the JSON.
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
            "recommended_fix": {"type": ["string", "null"]},
        },
        "required": ["relation_type", "score", "coverage", "evidence_quote"],
    }}},
    "required": ["relations"],
}

NER_SYSTEM = """Extract product facts from an Amazon baby/toy listing. Only extract facts stated in the text;
never infer or invent. Return JSON with these keys:
materials: list of {"name": str, "detail": str|null}  (e.g. "European beechwood", "food-grade silicone")
dimensions_weight: {"length_cm": num|null, "width_cm": num|null, "diameter_cm": num|null, "weight_g": num|null, "raw": [str]}
  (convert inches x2.54 and ounces x28.35; keep the original strings in raw)
age_guidance: {"min_months": int|null, "max_months": int|null, "raw": str|null}
safety_certs: list of {"standard": str, "evidence": str}  (ASTM F963, CPSIA, EN71, BPA free, phthalate free, lead free)
functional_claims: list of {"claim": str, "is_medical": bool}  (is_medical=true for pain relief, soothing, healing)
acoustic_sensory: {"sound": str|null, "textures": [str], "colors": [str]}
"""

NER_SCHEMA = {
    "type": "object",
    "properties": {
        "materials": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "detail": {"type": ["string", "null"]}}, "required": ["name"]}},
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
(set when the query is for an accessory used WITH the core product, e.g. "teether clip")}.
Return {"intents": [...]} in the same order as the input."""

RUFUS_SYSTEM = """You simulate Amazon Rufus answering a shopper's question about one product using ONLY the
provided PDP text. Do not use outside knowledge. If the PDP does not contain the answer, say so.
For each question return {"buyer_question", "simulated_answer", "answerable" (bool), "evidence_quotes"
(list of spans copied character-for-character from the PDP), "missing_info" (what the PDP should add, or null)}.
Return {"answers": [...]} in the input order."""

RUFUS_QUESTION_SYSTEM = """You predict the questions shoppers most often ask Amazon Rufus before buying a product.
Use the review friction themes, customer Q&A and query intents provided. Return the 8 highest-impact,
distinct questions as {"questions": [str, ...]} ordered by expected frequency."""

REWRITE_SYSTEM = """You rewrite an Amazon listing for a baby/toy product to improve search relevance and Rufus
answerability with ZERO keyword regression. Hard rules:
1. Every protected keyword root listed must appear in the title, bullets or backend search terms of your
   rewrite (exact word, singular or plural). This is checked automatically; any miss rejects the rewrite.
2. Title max 200 characters, no characters from: ! $ ? _ { } ^ ~ # < > *  and no word more than twice.
3. Exactly 5 bullets, each 10-255 characters. Start each with a short capitalised benefit label.
4. No medical or therapeutic claims (pain, relief, soothe gums, heal, prevent), no absolute safety claims
   ("100% safe", "non-toxic", "choke-proof"), no promotional words (best seller, sale, #1, best gift),
   no competitor brands, no emoji, no URLs.
5. State the age grade in the title. State tested standards (ASTM F963, CPSIA) as facts if the source does.
6. Backend search terms under 249 bytes, lowercase, space-separated, no words already in the title/bullets.
7. Never invent facts that are not in the source listing.
Return {"title", "bullets": [5 strings], "description", "backend_keywords",
"change_rationale": [{"field", "change", "reason"}]}."""

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "bullets": {"type": "array", "items": {"type": "string"}, "minItems": 5, "maxItems": 5},
        "description": {"type": "string"},
        "backend_keywords": {"type": "string"},
        "change_rationale": {"type": "array", "items": {"type": "object"}},
    },
    "required": ["title", "bullets", "description", "backend_keywords", "change_rationale"],
}
