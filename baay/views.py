import json
import logging
import os
import pickle
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordResetView, PasswordResetConfirmView
from django.contrib.messages.views import SuccessMessageMixin
from django.core.paginator import Paginator
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout
from django.contrib import messages
from django.urls import reverse, reverse_lazy
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.utils.encoding import force_bytes
from django.contrib.auth.tokens import default_token_generator
from django.db import IntegrityError, transaction
from django.db.models import (
    Q,
    Sum,
    Count,
    Avg,
    F,
    OuterRef,
    Subquery,
    Prefetch,
    ExpressionWrapper,
    DecimalField as ModelDecimalField,
    Value,
)
from django.db.models.functions import TruncMonth, Coalesce
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.vary import vary_on_headers

from Andd_Baayi import settings
from .dashboard_logic import get_unified_dashboard_context
from baay.forms import (
    CustomUserCreationForm,
    EmailOrUsernameAuthenticationForm,
    ProjetForm,
    InvestissementForm,
    ProjetProduitForm,
    RendementFinalForm,
    PlantDetailsForm,
    FermeForm,
    MembreFermeForm,
    DemandeAccesFermeForm,
    TacheForm,
    TacheStatutForm,
    AjouterProduitProjetForm,
)
from baay.messaging_contract import (
    build_inbox_update_event_v1_light,
    build_message_event_v1,
    build_reaction_updated_event_v1,
    build_read_receipt_event_v1,
    build_unread_count_event_v1,
)
from baay.services import (
    CloudinaryPreset,
    cloudinary_img_lazy_attrs,
    cloudinary_sahara_url,
    product_placeholder_data_uri,
)
from django.contrib.contenttypes.models import ContentType

from baay.models import (
    AnalyseImageCulture,
    CampagneProjet,
    Commentaire,
    HistoriqueSol,
    Profile,
    Projet,
    ProduitAgricole,
    PhotoProduitAgricole,
    PrevisionFeatures,
    PrevisionRecolte,
    ProjetProduit,
    Localite,
    Investissement,
    Ferme,
    MembreFerme,
    Cooperative,
    MembreCooperative,
    DemandeAccesFerme,
    Tache,
    Conversation,
    Message,
    MessageReaction,
    ParticipationConversation,
    bump_participation_last_read,
)
from baay import dashboard_services
from baay.rate_limiter import rate_limit
from baay.permissions import (
    ROLES_TECHNIQUES,
    fermes_accessibles_qs,
    peut_changer_statut_tache,
    peut_creer_projet,
    peut_modifier_projet,
    peut_modifier_semis,
    peut_modifier_tache,
    peut_supprimer_projet,
    peut_supprimer_semis,
    peut_supprimer_tache,
    peut_modifier_investissement,
    peut_voir_investissements,
    peut_voir_investissements_any,
    peut_voir_kpi_roi_projet,
    peut_voir_projet,
    peut_voir_semis,
    peut_voir_tache,
    projets_accessibles_qs,
    projets_accessibles_kpi_roi_qs,
    role_dans_ferme,
    roles_assignables_par,
)
from baay.services import (
    calculer_kpis_financiers_globaux,
    calculer_kpis_financiers_par_projet,
    calculer_kpis_financiers_projet,
    check_budget_status,
    check_projet_produit_budget_status,
    create_demande_acces_ferme,
    ensure_profile_for_user,
    get_prevision_affichee_projet,
    get_weather_data,
    investissement_montant_expr,
    suggerer_semis_saison_suivante,
    total_investissements_projet,
    transition_demande_acces,
    update_prediction_for_projet_produit,
)
from baay.services.inventory_service import synchroniser_recoltes_projet


def _campagne_nom_unique(projet, base_nom):
    nom = base_nom
    suffix = 2
    while CampagneProjet.objects.filter(projet=projet, nom=nom).exists():
        nom = f"{base_nom} ({suffix})"
        suffix += 1
    return nom


def _creer_campagne_initiale_si_perenne(projet):
    if projet.type_cycle != Projet.TYPE_CYCLE_PERENNE or projet.campagnes.exists():
        return None
    annee = projet.date_lancement.year if projet.date_lancement else timezone.localdate().year
    statut_campagne = (
        CampagneProjet.STATUT_FINI
        if projet.statut in Projet.statuts_fin_activite()
        else CampagneProjet.STATUT_EN_COURS
    )
    return CampagneProjet.objects.create(
        projet=projet,
        nom=_campagne_nom_unique(projet, f"Campagne {annee}"),
        saison=str(annee),
        date_debut=projet.date_lancement or timezone.localdate(),
        date_fin=projet.date_fin or (timezone.localdate() if statut_campagne == CampagneProjet.STATUT_FINI else None),
        statut=statut_campagne,
        rendement_total=projet.rendement_total_final or None,
    )
from baay.core_services import compute_previsions_for_projet, get_weather_by_coords

# Optional ML imports - these are large dependencies that may not be available in serverless
ML_AVAILABLE = False
try:
    import numpy as np
    import pandas as pd
    from sklearn.metrics import r2_score, mean_absolute_error, mean_squared_error
    from sklearn.ensemble import RandomForestRegressor
    from sklearn.model_selection import RandomizedSearchCV, train_test_split
    ML_AVAILABLE = True
except ImportError:
    np = None
    pd = None
    logging.warning("ML dependencies (numpy, pandas, scikit-learn) not available. ML features disabled.")

# Optional Gemini import
try:
    from google import genai
    GEMINI_AVAILABLE = True
except ImportError:
    genai = None
    GEMINI_AVAILABLE = False
    logging.warning("Google Generative AI not available. Chatbot disabled.")

# Vue pour la page d'accueil
def home_view(request):
    from django.contrib.auth import get_user_model
    User = get_user_model()

    nb_users = User.objects.count()
    nb_projets = Projet.objects.count()
    nb_localites = (
        Projet.objects.values('localite_id').distinct().count()
        if nb_projets
        else 0
    )
    # Chiffres publics uniquement lorsqu’il y a une activité réelle (évite « 0+ » et faux placeholders).
    show_trust_metrics = nb_users > 0 and nb_projets > 0

    context = {
        'stats': {
            'nb_users': nb_users,
            'nb_projets': nb_projets,
            'nb_localites': nb_localites,
            'show_trust_metrics': show_trust_metrics,
        }
    }

    if request.user.is_authenticated:
        try:
            projets_user = projets_accessibles_qs(request.user.profile).select_related(
                'ferme',
                'ferme__proprietaire__user',
                'ferme__localite',
                'localite',
                'culture',
            ).prefetch_related(
                Prefetch(
                    'ferme__membres',
                    queryset=MembreFerme.objects.select_related('utilisateur__user'),
                ),
            )
            projets_actifs = projets_user.filter(statut='en_cours').count()
            prochain_semis = projets_user.order_by('-date_lancement').first()
            context['projets_actifs'] = projets_actifs
            context['prochain_projet'] = prochain_semis
        except Exception as e:
            logger.error("Erreur home_view", exc_info=True)
            context['projets_actifs'] = 0
            context['prochain_projet'] = None

    return render(request, 'home.html', context)


def cgu_view(request):
    return render(request, 'legal/cgu.html')


def confidentialite_view(request):
    return render(request, 'legal/confidentialite.html')


@login_required
def onboarding_wizard_view(request):
    """Routeur d'onboarding selon le type de compte.

    - fermier      : assistant ferme (1) → projet (2) → diagnostic (3)
    - cooperative  : création de la coopérative
    - technicien / ouvrier : écran « rejoindre une ferme »
    """
    profile = request.user.profile
    if profile.onboarding_completed:
        return redirect('dashboard')

    # Pas encore choisi son type de compte → écran de choix
    if not profile.account_type:
        return redirect('choix_profil')

    # Technicien / ouvrier : ne créent pas de ferme, ils en rejoignent une
    if profile.account_type in (Profile.ACCOUNT_TYPE_TECHNICIEN, Profile.ACCOUNT_TYPE_OUVRIER):
        # S'ils ont déjà rejoint une ferme, l'onboarding est terminé
        if Ferme.objects.filter(membres__utilisateur=profile).exists():
            profile.onboarding_completed = True
            profile.save(update_fields=['onboarding_completed'])
            return redirect('dashboard')
        return render(request, 'onboarding/rejoindre.html', {
            'account_type': profile.account_type,
        })

    # Coopérative : créer l'entité si ce n'est pas déjà fait
    if profile.account_type == Profile.ACCOUNT_TYPE_COOPERATIVE:
        a_une_coop = MembreCooperative.objects.filter(
            utilisateur=profile, role=MembreCooperative.ROLE_ADMIN,
        ).exists()
        if not a_une_coop:
            return redirect('creer_cooperative')
        profile.onboarding_completed = True
        profile.save(update_fields=['onboarding_completed'])
        return redirect('dashboard')

    # fermier (défaut) → assistant ferme → projet → diagnostic (logique existante)
    has_any_ferme = Ferme.objects.filter(
        Q(proprietaire=profile) | Q(membres__utilisateur=profile)
    ).exists()
    owns_ferme = Ferme.objects.filter(proprietaire=profile).exists()

    if has_any_ferme and not owns_ferme:
        profile.onboarding_completed = True
        profile.save(update_fields=['onboarding_completed'])
        return redirect('dashboard')

    has_any_projet = projets_accessibles_qs(profile).exists()

    premiere_ferme = (
        Ferme.objects.filter(proprietaire=profile).order_by('date_creation').first()
    )
    creer_projet_url = reverse('creer_projet')
    if premiere_ferme:
        creer_projet_url = f'{creer_projet_url}?ferme={premiere_ferme.id}'

    if not has_any_ferme:
        onboarding_step = 1
    elif not has_any_projet:
        onboarding_step = 2
    else:
        onboarding_step = 3

    return render(
        request,
        'onboarding/wizard.html',
        {
            'onboarding_step': onboarding_step,
            'premiere_ferme': premiere_ferme,
            'creer_projet_url': creer_projet_url,
        },
    )


@login_required
@require_POST
def onboarding_complete_view(request):
    """Marque l'assistant comme terminé (« Plus tard » ou fin du parcours)."""
    request.user.profile.onboarding_completed = True
    request.user.profile.save(update_fields=['onboarding_completed'])
    messages.success(request, "Bienvenue sur votre espace — vous pouvez créer d'autres fermes ou projets quand vous voulez.")
    return redirect('dashboard')


@login_required
def choix_profil_view(request):
    """Écran « Comment utilisez-vous Andd Baay ? » — définit Profile.account_type.

    Ne donne aucun droit : ne fait que router l'onboarding.
    """
    profile = request.user.profile
    # account_type déjà défini → on redirige, sauf si l'utilisateur veut
    # explicitement re-choisir son profil (bouton « Retour »).
    if profile.account_type and not request.GET.get('changer'):
        return redirect('onboarding')

    if request.method == 'POST':
        choix = request.POST.get('account_type')
        if choix in dict(Profile.ACCOUNT_TYPE_CHOICES):
            profile.account_type = choix
            profile.save(update_fields=['account_type'])
            return redirect('onboarding')
        messages.error(request, "Merci de choisir un type de profil.")

    return render(request, 'onboarding/choix_profil.html', {
        'choices': Profile.ACCOUNT_TYPE_CHOICES,
    })


@login_required
def creer_cooperative_view(request):
    """Création d'une coopérative. Le créateur en devient admin / président."""
    profile = request.user.profile

    if request.method == 'POST':
        nom = (request.POST.get('nom') or '').strip()
        description = (request.POST.get('description') or '').strip()
        localite_id = request.POST.get('localite') or None

        if not nom:
            messages.error(request, "Le nom de la coopérative est obligatoire.")
        else:
            coop = Cooperative(nom=nom, description=description)
            if localite_id:
                loc = Localite.objects.filter(id=localite_id).select_related('region').first()
                if loc:
                    coop.localite = loc
                    coop.region = loc.region
                    coop.pays = loc.pays or (loc.region.pays if loc.region_id else None)
            coop.save()
            MembreCooperative.objects.create(
                cooperative=coop,
                utilisateur=profile,
                role=MembreCooperative.ROLE_ADMIN,
                peut_gerer_membres=True,
            )
            if profile.account_type != Profile.ACCOUNT_TYPE_COOPERATIVE:
                profile.account_type = Profile.ACCOUNT_TYPE_COOPERATIVE
                profile.save(update_fields=['account_type'])
            profile.onboarding_completed = True
            profile.save(update_fields=['onboarding_completed'])
            messages.success(request, f"Coopérative « {coop.nom} » créée. Vous en êtes l'administrateur.")
            return redirect('cooperative_detail', coop_id=coop.id)

    localites = Localite.objects.select_related('region').order_by('nom')
    return render(request, 'onboarding/creer_cooperative.html', {'localites': localites})


def page_not_found_view(request, exception=None):
    """Page 404 personnalisée — utilisée automatiquement lorsque DEBUG=False."""
    return render(request, '404.html', status=404)


def page_not_found_preview(request):
    """Aperçu de la 404 en local (DEBUG=True uniquement ; réponse HTTP 200)."""
    return render(request, '404.html', status=200)


def _send_confirmation_email(user, request):
    """Send email confirmation link using Django token generator."""
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    domain = request.get_host()
    protocol = 'https' if request.is_secure() else 'http'
    confirm_url = f"{protocol}://{domain}/confirm-email/{uid}/{token}/"

    subject = "Confirmez votre compte Andd Baay"
    message_text = (
        f"Bonjour {user.first_name or user.username},\n\n"
        f"Merci de votre inscription sur Andd Baay.\n"
        f"Cliquez sur le lien ci-dessous pour activer votre compte :\n\n"
        f"{confirm_url}\n\n"
        f"Si vous n'avez pas créé ce compte, ignorez cet email.\n\n"
        f"L'équipe Andd Baay"
    )
    message_html = (
        f"<p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>"
        f"<p>Merci de votre inscription sur Andd Baay.</p>"
        f"<p><a href='{confirm_url}' style='padding:12px 24px;background:#d4af37;color:#fff;text-decoration:none;border-radius:8px;'>"
        f"Activer mon compte</a></p>"
        f"<p>Si le bouton ne fonctionne pas, copiez ce lien :<br>{confirm_url}</p>"
        f"<p>Si vous n'avez pas créé ce compte, ignorez cet email.</p>"
    )

    from django.core.mail import EmailMultiAlternatives
    email = EmailMultiAlternatives(
        subject=subject,
        body=message_text,
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'no-reply@anddbaay.local'),
        to=[user.email],
    )
    email.attach_alternative(message_html, "text/html")
    try:
        email.send(fail_silently=False)
        logger.info("Confirmation email sent to %s", user.email)
    except Exception:
        logger.exception("Failed to send confirmation email to %s", user.email)
        raise


# Vue pour l'inscription
def register_view(request):
    if request.method == 'POST':
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.is_active = False  # Account inactive until email confirmed
            user.save()

            # Update profile phone number
            profile = user.profile
            profile.phone_number = form.cleaned_data['phone_number']
            profile.save()

            # Send confirmation email
            try:
                _send_confirmation_email(user, request)
            except Exception:
                # Roll back the inactive user so they can retry registration
                user.delete()
                messages.error(
                    request,
                    "Impossible d'envoyer l'email de confirmation pour le moment. Veuillez réessayer plus tard."
                )
                return render(request, 'auth/register.html', {'form': form})

            messages.success(
                request,
                "Inscription réussie ! Un email de confirmation a été envoyé. Cliquez sur le lien pour activer votre compte."
            )
            return redirect('login')
    else:
        form = CustomUserCreationForm()
    return render(request, 'auth/register.html', {'form': form})


def confirm_email_view(request, uidb64, token):
    """Activate account after user clicks confirmation link in email."""
    from django.contrib.auth.models import User
    try:
        uid = urlsafe_base64_decode(uidb64).decode()
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is not None and default_token_generator.check_token(user, token):
        user.is_active = True
        user.save()
        messages.success(request, "Votre compte est activé ! Vous pouvez maintenant vous connecter.")
        return redirect('login')
    else:
        messages.error(request, "Le lien de confirmation est invalide ou a expiré.")
        return redirect('login')

class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    """Sends a notification email after a successful password reset."""
    template_name = 'auth/password_reset_confirm.html'
    success_url = reverse_lazy('password_reset_complete')

    def form_valid(self, form):
        user = form.user
        response = super().form_valid(form)
        messages.success(
            self.request,
            "Votre mot de passe a été réinitialisé avec succès. Vous pouvez vous connecter.",
        )

        # Send password change notification email
        from django.core.mail import EmailMultiAlternatives
        from django.template.loader import render_to_string

        domain = self.request.get_host()
        protocol = 'https' if self.request.is_secure() else 'http'
        ctx = {
            'user': user,
            'domain': domain,
            'protocol': protocol,
        }

        subject = render_to_string('registration/password_change_subject.txt', ctx).strip()
        html_body = render_to_string('registration/password_change_email.html', ctx)
        text_body = (
            f"Bonjour {user.first_name or user.username},\n\n"
            f"Votre mot de passe a été modifié avec succès.\n\n"
            f"Si vous n'êtes pas à l'origine de ce changement, réinitialisez-le immédiatement :\n"
            f"{protocol}://{domain}/password_reset/\n\n"
            f"L'équipe Andd Baay"
        )

        email = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'no-reply@anddbaay.local'),
            to=[user.email],
        )
        email.attach_alternative(html_body, "text/html")
        try:
            email.send(fail_silently=False)
            logger.info("Password change notification sent to %s", user.email)
        except Exception:
            logger.exception("Failed to send password change notification to %s", user.email)
            # Do not raise — the password was already changed successfully

        return response


# Vue pour la connexion
def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        form = EmailOrUsernameAuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            if not user.is_active:
                messages.error(
                    request,
                    "Votre compte n'est pas encore activé. Vérifiez vos emails et cliquez sur le lien de confirmation."
                )
                return redirect('login')
            login(request, user)
            hello = (user.first_name or "").strip() or (user.email or user.username)
            messages.success(request, f"Bienvenue, {hello} !")
            return redirect('dashboard')
    else:
        form = EmailOrUsernameAuthenticationForm()
    return render(request, 'auth/login.html', {'form': form})

# Vue pour la déconnexion
@require_POST
def logout_view(request):
    logout(request)
    messages.success(request, "Vous avez été déconnecté avec succès.")
    return redirect('home')

class CustomPasswordResetView(SuccessMessageMixin, PasswordResetView):
    # Use the non-empty auth templates (the registration/ ones were left empty).
    template_name = 'auth/password_reset_form.html'
    email_template_name = 'registration/password_reset_email.html'
    subject_template_name = 'registration/password_reset_subject.txt'
    success_url = reverse_lazy('password_reset_done')
    success_message = (
        "Si cette adresse correspond à un compte, vous recevrez un email "
        "avec les instructions pour réinitialiser votre mot de passe."
    )



logger = logging.getLogger(__name__)


def _htmx_request(request):
    """True when the request is issued by HTMX (header set by htmx.js)."""
    return (request.headers.get('HX-Request') or '').lower() == 'true'

# Create Gemini client only if available
client = None
if GEMINI_AVAILABLE and hasattr(settings, 'GEMINI_API_KEY') and settings.GEMINI_API_KEY:
    try:
        client = genai.Client(api_key=settings.GEMINI_API_KEY)
    except Exception as e:
        logger.error(f"Failed to initialize Gemini client: {e}", exc_info=True)

# Maximum allowed prompt length for chatbot
MAX_PROMPT_LENGTH = 4000




# Gemini models to try in order (free tier quota varies per model)
GEMINI_MODELS = [
    "gemini-2.0-flash-lite",
    "gemini-1.5-flash-8b",
    "gemini-1.5-flash",
    "gemini-2.0-flash",
]

SYSTEM_PROMPT = """Tu es Baay AI, l'assistant agricole intelligent de la plateforme Andd Baay. 
Tu aides les agriculteurs sénégalais et ouest-africains avec :
- Les cultures locales : mil, sorgho, maïs, arachide, niébé, riz, manioc, igname, coton, sésame, pastèque
- Les techniques de semis, irrigation, fertilisation et récolte adaptées au Sahel
- Les maladies et ravageurs courants (mildiou, chenille légionnaire, etc.)
- La météo agricole et les saisons des pluies (hivernage)
- Les prédictions de rendement et la gestion financière des exploitations
- Les conseils en wolof ou français selon la préférence

Réponds toujours en français (sauf si la question est en wolof). 
Sois précis, pratique et adapté aux réalités locales. 
Limite tes réponses à 300 mots maximum.
Si une question n'est pas agricole, redirige poliment vers ton domaine d'expertise."""

def _sanitize_chatbot_input(prompt):
    """Sanitize and validate chatbot input."""
    if not prompt or not isinstance(prompt, str):
        return None, "Message is required and must be a string."
    prompt = prompt.strip()
    if len(prompt) == 0:
        return None, "Message cannot be empty."
    if len(prompt) > MAX_PROMPT_LENGTH:
        return None, f"Message exceeds maximum length of {MAX_PROMPT_LENGTH} characters."
    sanitized = prompt.replace('\x00', '')
    return sanitized, None

def _call_gemini(full_prompt):
    """Try Gemini models in order, return (text, model_used) or raise last exception."""
    last_error = None
    for model in GEMINI_MODELS:
        try:
            response = client.models.generate_content(
                model=model,
                contents=full_prompt,
            )
            return response.text, model
        except Exception as e:
            logger.error(f"Erreur appel Gemini: {e}", exc_info=True)
            last_error = e
            error_str = str(e)
            # Only retry on quota/rate-limit errors
            if '429' in error_str or 'RESOURCE_EXHAUSTED' in error_str or 'rate' in error_str.lower():
                logger.warning(f"Model {model} quota exceeded, trying next...")
                continue
            # For other errors (auth, invalid, etc.) fail immediately
            raise
    raise last_error

# Chatbot — CSRF enabled, login required for security
@login_required
@rate_limit("chatbot", get_config=lambda: getattr(settings, "CHATBOT_RATE_LIMIT", {"max_requests": 10, "window_seconds": 60}))
def ask_chatbot(request):
    if not client:
        return JsonResponse({
            'error': 'Le chatbot IA est temporairement indisponible. Clé API non configurée.'
        }, status=503)

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            raw_prompt = data.get('message', '')
            history = data.get('history', [])  # List of {role, text} from frontend

            # Sanitize input
            prompt, error = _sanitize_chatbot_input(raw_prompt)
            if error:
                logger.warning(f"Chatbot validation error: {error} | Received: '{raw_prompt}' (type: {type(raw_prompt)})")
                return JsonResponse({'error': error}, status=400)

            # Build conversation with system context + history
            conversation_parts = [SYSTEM_PROMPT, "\n\n"]
            for msg in history[-6:]:  # Keep last 6 exchanges to avoid token bloat
                role = msg.get('role', 'user')
                text = msg.get('text', '')[:500]  # Trim history messages
                if role == 'user':
                    conversation_parts.append(f"Utilisateur: {text}")
                else:
                    conversation_parts.append(f"Baay AI: {text}")
            conversation_parts.append(f"\nUtilisateur: {prompt}\nBaay AI:")

            full_prompt = "\n".join(conversation_parts)

            text, model_used = _call_gemini(full_prompt)
            logger.info(f"Chatbot answered via {model_used}")
            return JsonResponse({'response': text, 'model': model_used})

        except json.JSONDecodeError:
            return JsonResponse({'error': 'Requête invalide.'}, status=400)
        except Exception as e:
            error_str = str(e)
            logger.error(f"Chatbot error: {type(e).__name__}: {e}", exc_info=True)

            # User-friendly French error messages
            if '403' in error_str or 'permission_denied' in error_str.lower() or 'leaked' in error_str.lower():
                return JsonResponse({
                    'error': '🚨 Votre clé API Gemini a été désactivée par Google car elle a fuité. Veuillez en créer une nouvelle.'
                }, status=403)
            elif '429' in error_str or 'RESOURCE_EXHAUSTED' in error_str:
                if 'limit: 0' in error_str:
                    return JsonResponse({
                        'error': '🚨 Le quota (Free Tier) est désactivé sur cette clé API (limit: 0). Il faut créer une nouvelle clé ou activer la facturation.'
                    }, status=429)
                else:
                    return JsonResponse({
                        'error': '⏳ Le quota de l\'assistant IA est temporairement épuisé. Réessayez dans quelques minutes.'
                    }, status=429)
            elif '401' in error_str or 'API_KEY' in error_str or 'auth' in error_str.lower():
                return JsonResponse({
                    'error': '🔑 Clé API invalide. Contactez l\'administrateur.'
                }, status=503)
            else:
                return JsonResponse({
                    'error': '❌ Une erreur est survenue. Veuillez réessayer.'
                }, status=500)

    return JsonResponse({'error': 'Méthode non autorisée.'}, status=405)


@login_required
@require_POST
@rate_limit("voice", get_config=lambda: getattr(settings, "VOICE_RATE_LIMIT", {"max_requests": 5, "window_seconds": 60}))
def api_vocal_query(request):
    """POST JSON { transcript | text, locale_hint? } — pipeline vocal simulée (STT/RAG/TTS stub)."""
    from baay.voice_assistant_service import run_vocal_query_pipeline

    try:
        data = json.loads(request.body.decode() or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "JSON invalide."}, status=400)
    transcript = (data.get("transcript") or data.get("text") or "").strip()
    if not transcript:
        return JsonResponse({"error": "Champ « transcript » ou « text » requis."}, status=400)
    locale_hint = (data.get("locale_hint") or data.get("lang") or "fr").strip()[:12]
    payload = run_vocal_query_pipeline(transcript_text=transcript, locale_hint=locale_hint)
    return JsonResponse(payload)


@login_required
def creer_projet(request):
    def _produits_with_form_state(form=None):
        produits = list(ProduitAgricole.objects.all())
        form_data = getattr(form, 'data', None)
        selected_ids = set()
        if form_data:
            selected_ids = set(form_data.getlist('produits_selection'))
        elif form is not None:
            raw_value = form['produits_selection'].value() or []
            selected_ids = {str(v) for v in raw_value}

        for produit in produits:
            produit_id = str(produit.id)
            produit.selected_on_form = produit_id in selected_ids
            produit.superficie_saisie = (form_data.get(f'superficie_{produit.id}') or '') if form_data else ''
        return produits

    ferme_id = request.GET.get('ferme')
    from_ferme = None
    if ferme_id:
        from_ferme = get_object_or_404(
            fermes_accessibles_qs(request.user.profile),
            id=ferme_id
        )
        if not peut_creer_projet(request.user.profile, from_ferme):
            messages.error(request, "Votre rôle ne vous permet pas de créer un projet dans cette ferme.")
            return redirect('liste_projets')

    if request.method == 'POST':
        projet_form = ProjetForm(request.POST, user=request.user, from_ferme=from_ferme)
        if projet_form.is_valid():
            projet = projet_form.save(commit=False)
            # Double-check permission after form validation (POST tampering guard)
            if not peut_creer_projet(request.user.profile, projet.ferme):
                messages.error(request, "Votre rôle ne vous permet pas de créer un projet dans cette ferme.")
                return redirect('liste_projets')
            projet.utilisateur = request.user.profile
            projet.save()

            # Create ProjetProduit entries for each selected product
            produits = projet_form.cleaned_data.get('produits_selection', [])
            superficies_par_produit = projet_form.cleaned_data.get('superficies_par_produit') or {}
            rendement_total = 0
            for produit in produits:
                surf = superficies_par_produit.get(str(produit.id))
                pp = ProjetProduit.objects.create(
                    projet=projet,
                    produit=produit,
                    superficie_allouee=surf,
                )
                # Calculate estimated yield based on product average and allocated area
                if produit.rendement_moyen and surf:
                    rendement_total += float(surf) * float(produit.rendement_moyen)

            # Set backwards compatibility - use first product as main culture
            if produits:
                projet.culture = produits[0]
                if not projet.rendement_estime:
                    projet.rendement_estime = rendement_total

            projet.save()
            _creer_campagne_initiale_si_perenne(projet)

            messages.success(request, "Le projet a été créé avec succès.")
            if not request.user.profile.onboarding_completed:
                return redirect('onboarding')
            if _htmx_request(request):
                resp = HttpResponse()
                resp['HX-Redirect'] = reverse('liste_projets')
                return resp
            return redirect('liste_projets')
        if _htmx_request(request):
            return render(
                request,
                'projets/partials/_creer_projet_form_fragment.html',
                {
                    'projet_form': projet_form,
                    'produits': _produits_with_form_state(projet_form),
                    'from_ferme': from_ferme,
                },
                status=422,
            )
    else:
        initial = {}
        if from_ferme:
            initial['ferme'] = from_ferme.id
            if from_ferme.pays:
                initial['pays'] = from_ferme.pays.id
            if from_ferme.localite:
                initial['localite'] = from_ferme.localite.id
        projet_form = ProjetForm(user=request.user, from_ferme=from_ferme, initial=initial)

    breadcrumbs = [
        ("Projets", reverse('liste_projets')),
        ("Nouveau projet", None),
    ]
    return render(request, 'projets/creer_projet.html', {
        'projet_form': projet_form,
        'produits': _produits_with_form_state(projet_form),
        'from_ferme': from_ferme,
        'breadcrumbs': breadcrumbs,
    })


@login_required
def modifier_projet(request, projet_id):
    projet = get_object_or_404(
        Projet.objects.select_related("ferme").prefetch_related("projet_produits__produit"),
        id=projet_id,
    )
    if not peut_modifier_projet(request.user.profile, projet):
        messages.error(request, "Vous n'avez pas le droit de modifier ce projet.")
        return redirect("detail_projet", projet_id=projet.id)
    rendement_form = None
    plant_details_form = None

    # Saisie rendements : ?finish=1, projet Fini ou Clôturé (lecture seule si clôturé), ou POST rendement
    show_rendement_form = (
        request.GET.get("finish") == "1"
        or projet.statut in Projet.statuts_fin_activite()
        or ("save_rendement" in request.POST)
    )
    saisie_rendements_possible = show_rendement_form and projet.statut != Projet.STATUT_CLOTURE

    if request.method == "POST":
        if projet.statut == Projet.STATUT_CLOTURE:
            messages.error(
                request,
                "Ce projet est clôturé comptablement : les fiches projet ne peuvent plus être modifiées ici.",
            )
            return redirect("detail_projet", projet_id=projet.id)
        if "save_rendement" in request.POST:
            # Ne pas binder ProjetForm au POST partiel (évite un formulaire incohérent en cas d'erreur)
            projet_form = ProjetForm(instance=projet, user=request.user, for_edit=True)
            plant_details_form = PlantDetailsForm(projet=projet)
            rendement_form = RendementFinalForm(request.POST, projet=projet)
            if rendement_form.is_valid():
                try:
                    with transaction.atomic():
                        for pp in projet.projet_produits.all():
                            rendement_key = f"rendement_{pp.id}"
                            date_key = f"date_recolte_{pp.id}"
                            rendement_saisi = rendement_form.cleaned_data.get(rendement_key)
                            if rendement_key in rendement_form.cleaned_data:
                                pp.rendement_final = rendement_saisi
                            if date_key in rendement_form.cleaned_data:
                                pp.date_recolte_effective = rendement_form.cleaned_data[date_key]
                            # ── Capture ML du rendement réel ──────────────────────────
                            # Pour qu'un rendement saisi devienne un label d'entraînement,
                            # il faut qu'un vecteur de features existe (le signal
                            # valider_label_ml_a_cloture remplit rendement_reel dessus).
                            # Si aucune prévision n'a été générée pendant la saison, on la
                            # crée maintenant : les features PRÉ-CAMPAGNE (sol, pluie, culture,
                            # mois de semis) sont invariantes, donc capturables a posteriori
                            # sans fuite. L'observation est RÉELLE (synthetique=False par défaut).
                            if rendement_saisi is not None and not PrevisionFeatures.objects.filter(
                                prevision__projet_produit=pp
                            ).exists():
                                try:
                                    update_prediction_for_projet_produit(pp)
                                except Exception as exc:
                                    logger.warning(
                                        "Capture features ML impossible pour %s : %s", pp, exc
                                    )
                            pp.save()   # déclenche le signal valider_label_ml_a_cloture

                        # Les rendements saisis alimentent l'inventaire de récoltes de
                        # la ferme (création/mise à jour idempotente du stock).
                        synchroniser_recoltes_projet(
                            projet, utilisateur=getattr(request.user, "profile", None)
                        )

                        projet_est_passe_fini = projet.statut != "fini"
                        if projet_est_passe_fini:
                            projet.statut = "fini"
                            projet.save(update_fields=["statut"])
                except Exception as exc:
                    logger.exception(
                        "Enregistrement des rendements finaux impossible pour %s : %s",
                        projet, exc,
                    )
                    rendement_form.add_error(
                        None,
                        "Les rendements n'ont pas été enregistrés car l'inventaire "
                        "des récoltes n'a pas pu être synchronisé. Veuillez réessayer.",
                    )
                else:
                    if projet_est_passe_fini:
                        messages.success(
                            request,
                            "Les rendements finaux ont été enregistrés ; le projet est passé au statut « Fini ». "
                            "La clôture comptable (blocage des écritures) se fait ensuite via les outils Finance.",
                        )
                    else:
                        messages.success(
                            request,
                            "Les rendements finaux ont été mis à jour.",
                        )
                    return redirect("detail_projet", projet_id=projet.id)

        else:
            projet_form = ProjetForm(request.POST, instance=projet, user=request.user, for_edit=True)

            if projet_form.is_valid():
                plant_details_form = PlantDetailsForm(request.POST, request.FILES, projet=projet)
                if plant_details_form.is_valid():
                    for pp in projet.projet_produits.all():
                        image_key = f"image_{pp.id}"
                        age_key = f"age_plant_{pp.id}"

                        if image_key in request.FILES:
                            from baay.forms import _compress_image_if_needed
                            pp.image = _compress_image_if_needed(request.FILES[image_key])
                        elif (
                            image_key in plant_details_form.cleaned_data
                            and plant_details_form.cleaned_data[image_key] is False
                        ):
                            if pp.image:
                                pp.image.delete()

                        if age_key in plant_details_form.cleaned_data:
                            pp.age_plant = plant_details_form.cleaned_data[age_key]

                        pp.save()
                else:
                    logger.error(
                        "Erreurs dans plant_details_form : %s",
                        plant_details_form.errors,
                    )
                    # Continue saving the main project even if plant details have errors,
                    # but log them so the admin knows.

                projet = projet_form.save(commit=False)
                projet.save()

                # Update products with per-product allocated surface (mirrors creer_projet)
                produits = projet_form.cleaned_data.get("produits_selection", [])
                superficies_par_produit = (
                    projet_form.cleaned_data.get("superficies_par_produit") or {}
                )
                existing_produits = set(
                    projet.projet_produits.values_list("produit_id", flat=True)
                )
                new_produits = set(p.id for p in produits)

                # Retirer les cultures décochées. Ne pas itérer le queryset tout en appelant
                # delete() sur chaque ligne : avec PostgreSQL / psycopg 3 cela invalide le
                # curseur serveur (_django_curs_* does not exist).
                to_drop_ids = list(
                    projet.projet_produits.filter(
                        produit_id__in=existing_produits - new_produits
                    ).values_list("pk", flat=True)
                )
                if to_drop_ids:
                    ProjetProduit.objects.filter(pk__in=to_drop_ids).delete()

                # Add new products and update existing ones with allocated surface
                for produit in produits:
                    surf = superficies_par_produit.get(str(produit.id))
                    if produit.id not in existing_produits:
                        ProjetProduit.objects.create(
                            projet=projet,
                            produit=produit,
                            superficie_allouee=surf,
                        )
                    elif surf is not None:
                        ProjetProduit.objects.filter(projet=projet, produit=produit).update(
                            superficie_allouee=surf,
                        )

                # Update backwards compatibility culture field
                if produits:
                    projet.culture = produits[0]
                    projet.save()

                _creer_campagne_initiale_si_perenne(projet)

                messages.success(request, "Le projet a ete modifie avec succes.")
                return redirect("detail_projet", projet_id=projet.id)
            else:
                # Form invalid — preserve plant_details_form with POST data so the
                # template can re-render submitted values and field errors.
                plant_details_form = PlantDetailsForm(
                    request.POST, request.FILES, projet=projet
                )
                logger.error("Erreurs dans projet_form : %s", projet_form.errors)
    else:
        projet_form = ProjetForm(instance=projet, user=request.user, for_edit=True)
        plant_details_form = PlantDetailsForm(projet=projet)
        if saisie_rendements_possible:
            rendement_form = RendementFinalForm(projet=projet)

    plants_data = []
    if plant_details_form:
        for pp in projet.projet_produits.all():
            plants_data.append({
                'nom': pp.produit.nom,
                'image_field': plant_details_form[f'image_{pp.id}'],
                'age_field': plant_details_form[f'age_plant_{pp.id}']
            })

    closure_rows = []
    if rendement_form is not None:
        for pp in projet.projet_produits.all():
            rk = f"rendement_{pp.id}"
            dk = f"date_recolte_{pp.id}"
            if rk in rendement_form.fields:
                closure_rows.append(
                    {
                        "pp": pp,
                        "r_field": rendement_form[rk],
                        "d_field": rendement_form[dk],
                    }
                )

    return render(request, 'projets/modifier_projet.html', {
        'projet_form': projet_form,
        'projet': projet,
        'rendement_form': rendement_form,
        'closure_rows': closure_rows,
        'show_rendement_form': show_rendement_form,
        'plant_details_form': plant_details_form,
        'plants_data': plants_data,
        'produits': ProduitAgricole.objects.all(),
    })


@login_required
@require_POST
def reprendre_campagne_projet(request, projet_id):
    projet = get_object_or_404(
        Projet.objects.prefetch_related("campagnes"),
        id=projet_id,
    )
    if not peut_modifier_projet(request.user.profile, projet):
        messages.error(request, "Vous n'avez pas le droit de modifier ce projet.")
        return redirect("detail_projet", projet_id=projet.id)
    if projet.type_cycle != Projet.TYPE_CYCLE_PERENNE:
        messages.error(request, "Seuls les projets perennes peuvent etre repris par campagne.")
        return redirect("detail_projet", projet_id=projet.id)

    precedente = projet.campagnes.order_by("-date_debut", "-date_creation").first()
    today = timezone.localdate()
    date_debut = precedente.date_fin + timedelta(days=1) if precedente and precedente.date_fin else today

    campagne = CampagneProjet.objects.create(
        projet=projet,
        nom=_campagne_nom_unique(projet, f"Campagne {date_debut.year}"),
        saison=str(date_debut.year),
        date_debut=date_debut,
        statut=CampagneProjet.STATUT_EN_COURS,
        campagne_precedente=precedente,
        notes=(
            f"Relance depuis {precedente.nom}."
            if precedente
            else "Premiere campagne suivie pour ce projet perenne."
        ),
    )

    update_fields = []
    if projet.statut in Projet.statuts_fin_activite():
        projet.statut = "en_cours"
        update_fields.append("statut")
    if projet.date_fin:
        projet.date_fin = None
        update_fields.append("date_fin")
    if update_fields:
        projet.save(update_fields=update_fields)

    messages.success(request, f"{campagne.nom} a ete creee pour reprendre le suivi.")
    return redirect("detail_projet", projet_id=projet.id)


@login_required
def supprimer_projet(request, projet_id):
    projet = get_object_or_404(Projet.objects.select_related('ferme'), id=projet_id)
    if not peut_supprimer_projet(request.user.profile, projet):
        messages.error(request, "Vous n'avez pas le droit de supprimer ce projet.")
        return redirect('liste_projets')

    if request.method == 'POST':
        projet.delete()
        messages.success(request, "Le projet a été supprimé avec succès.")
        return redirect('liste_projets')

    return render(request, 'projets/confirmer_suppression.html', {
        'projet': projet,
    })

@login_required
def supprimer_projets(request):
    if request.method == 'POST':
        projets_ids = request.POST.getlist('projets')
        if projets_ids:
            projets_a_supprimer = [
                projet.id
                for projet in Projet.objects.filter(id__in=projets_ids).select_related('ferme')
                if peut_supprimer_projet(request.user.profile, projet)
            ]
            Projet.objects.filter(id__in=projets_a_supprimer).delete()
            messages.success(request, f"{len(projets_ids)} projet(s) supprimé(s) avec succès.")
        else:
            messages.warning(request, "Aucun projet sélectionné.")
    return redirect('liste_projets')


@login_required
def ajouter_projet_produit(request, projet_id):
    """Ajouter un nouveau produit (culture) à un projet existant."""
    projet = get_object_or_404(
        Projet.objects.select_related('ferme'),
        id=projet_id,
    )
    if not peut_modifier_semis(request.user.profile, projet.projet_produits.first()):
        # Fallback : permettre propriétaire/manager du projet
        if role_dans_ferme(request.user.profile, projet.ferme) not in ROLES_TECHNIQUES:
            messages.error(request, "Vous n'avez pas le droit d'ajouter un produit à ce projet.")
            return redirect('detail_projet', projet_id=projet.id)

    if request.method == 'POST':
        form = AjouterProduitProjetForm(request.POST, projet=projet)
        if form.is_valid():
            from decimal import Decimal
            ProjetProduit.objects.create(
                projet=projet,
                produit=form.cleaned_data['produit'],
                superficie_allouee=form.cleaned_data.get('superficie_allouee') or None,
                date_semis=form.cleaned_data.get('date_semis') or None,
                date_recolte_prevue=form.cleaned_data.get('date_recolte_prevue') or None,
            )
            messages.success(
                request,
                f"'{form.cleaned_data['produit'].nom}' ajouté au projet avec succès."
            )
            return redirect('detail_projet', projet_id=projet.id)
    else:
        form = AjouterProduitProjetForm(projet=projet)

    return render(request, 'projets/ajouter_projet_produit.html', {
        'form': form,
        'projet': projet,
    })


@login_required
def ajouter_investissement(request, projet_id):
    # Vérifier que le projet appartient à l'utilisateur connecté
    projet = get_object_or_404(Projet.objects.select_related('ferme'), id=projet_id)
    if projet.statut == Projet.STATUT_CLOTURE:
        messages.error(
            request,
            "Impossible d'ajouter un investissement : le projet est clôturé.",
        )
        return redirect('detail_projet', projet_id=projet.id)
    if not peut_modifier_investissement(request.user.profile, projet):
        messages.error(
            request,
            "Seuls le propriétaire ou un manager enregistrés comme membres de la ferme peuvent modifier le budget (investissements).",
        )
        return redirect('detail_projet', projet_id=projet.id)

    if request.method == 'POST':
        investissement_form = InvestissementForm(request.POST, projet=projet)
        if investissement_form.is_valid():
            investissement = investissement_form.save(commit=False)
            investissement.projet = projet  # Associer l'investissement au projet
            investissement.save()
            # Lien automatique avec le stock d'intrants si catégorie = intrant
            from baay.services.inventory_service import lier_investissement_a_stock
            lier_investissement_a_stock(investissement)
            st = check_budget_status(projet.id)
            stp = (
                check_projet_produit_budget_status(investissement.projet_produit_id)
                if investissement.projet_produit_id
                else {}
            )
            over = (st.get("applicable") and st.get("over_budget")) or (
                stp.get("applicable") and stp.get("over_budget")
            )
            if not over:
                messages.success(request, "Investissement enregistré.")
            return redirect('detail_projet', projet_id=projet.id)
    else:
        investissement_form = InvestissementForm(projet=projet)

    superficie_par_culture = {
        str(pp.pk): float(pp.superficie_allouee) if pp.superficie_allouee is not None else None
        for pp in projet.projet_produits.only("id", "projet_id", "superficie_allouee")
    }

    return render(request, 'projets/ajouter_investissement.html', {
        'projet': projet,
        'investissement_form': investissement_form,
        'superficie_par_culture_json': json.dumps(superficie_par_culture),
    })

@login_required
def detail_projet(request, projet_id):
    # Recuperer le projet pour l'utilisateur connecte
    projet = get_object_or_404(
        Projet.objects.select_related(
            'ferme',
            'ferme__proprietaire__user',
            'ferme__localite',
            'ferme__pays',
            'culture',
            'localite',
            'pays',
            'utilisateur__user',
        ).prefetch_related(
            Prefetch(
                'ferme__membres',
                queryset=MembreFerme.objects.select_related('utilisateur__user'),
            ),
            Prefetch(
                'culture__photos',
                queryset=PhotoProduitAgricole.objects.only('id', 'produit_id', 'image', 'description'),
            ),
            Prefetch(
                'previsions',
                queryset=PrevisionRecolte.objects.order_by('-date_prediction'),
            ),
            Prefetch(
                'taches',
                # Inclut tous les champs nécessaires au template ET au calcul taux_avancement.
                # Le résultat est mis en cache comme _taches_for_avancement :
                #   - _taches_avancement_stats() le lit sans repasser en DB
                #   - la vue l'utilise directement pour taches_projet (pas de 2e requête)
                queryset=Tache.objects.exclude(statut='annulee').select_related(
                    "assigne_a__user", "assigne_par__user"
                ).order_by("statut", "date_echeance", "-date_creation"),
                to_attr='_taches_for_avancement',
            ),
        ),
        id=projet_id,
    )
    if not peut_voir_projet(request.user.profile, projet):
        messages.error(request, "Vous n'avez pas accès à ce projet.")
        return redirect('liste_projets')

    # Recuperer les investissements associes au projet (si autorise)
    can_view_investissements = peut_voir_investissements(request.user.profile, projet.ferme)

    # Évaluer investissements UNE seule fois en liste pour éviter le double-hit DB
    # (aggregate SQL + template for-loop évalueraient le queryset deux fois sinon)
    investissement_total_fcfa = None
    if can_view_investissements:
        inv_expr = investissement_montant_expr()
        # 1re requête : agrégat (SUM rapide)
        investissement_total_fcfa = projet.investissement_set.aggregate(
            t=Coalesce(Sum(inv_expr), Value(Decimal("0")))
        )["t"]
        # 2e requête : données complètes pour le template — évalué une seule fois
        investissements = list(
            projet.investissement_set.select_related(
                "projet", "projet_produit", "projet_produit__produit"
            ).all()
        )
    else:
        investissements = []

    # Analyses de sol de la ferme
    analyses_sol = list(
        projet.ferme.historiques_sol.select_related(
            "culture_precedente"
        ).order_by("-date_mesure")[:5]
    )

    if (
        projet.ferme.latitude is not None
        and projet.ferme.longitude is not None
    ):
        map_latitude = float(projet.ferme.latitude)
        map_longitude = float(projet.ferme.longitude)
        map_source = "ferme"
        map_source_label = "Coordonnées GPS de la ferme"
    elif projet.localite_id and projet.localite.latitude is not None and projet.localite.longitude is not None:
        map_latitude = float(projet.localite.latitude)
        map_longitude = float(projet.localite.longitude)
        map_source = "localite"
        map_source_label = "Coordonnées de la localité"
    else:
        map_latitude = 14.497401
        map_longitude = -14.452362
        map_source = "default"
        map_source_label = "Position par défaut"

    # Prévision(s) liée(s) aux ProjetProduit — affichage agrégé
    prediction = get_prevision_affichee_projet(projet)

    # Recuperer les produits du projet avec leurs previsions individuelles
    projet_produits = list(
        projet.projet_produits
        .select_related('produit', 'projet__localite')
        .prefetch_related(
            'prevision',
            Prefetch(
                'analyses_image',
                queryset=AnalyseImageCulture.objects.order_by('-date_creation')[:1],
                to_attr='_derniere_analyse',
            ),
        )
        .all()
    )
    superficie_allouee_totale = (
        sum((pp.superficie_allouee or Decimal('0')) for pp in projet_produits) or Decimal('0')
    )
    superficie_restante = None
    superficie_overallocated = False
    ferme_superficie_totale = projet.ferme.superficie_totale
    if ferme_superficie_totale is not None:
        superficie_restante = ferme_superficie_totale - superficie_allouee_totale
        superficie_overallocated = superficie_restante < 0

    # Pre-calculate photos
    plant_photos = []
    for pp in projet_produits:
        title = pp.produit.nom
        subtitle = f"Age: {pp.age_plant} jours" if pp.age_plant else ""
        if pp.image:
            attrs = cloudinary_img_lazy_attrs(
                pp.image, preset=CloudinaryPreset.DETAIL, alt=title
            ) or {}
            plant_photos.append(
                {
                    "url": attrs.get("src") or cloudinary_sahara_url(pp.image, preset=CloudinaryPreset.DETAIL),
                    "srcset": attrs.get("srcset", ""),
                    "sizes": attrs.get("sizes", ""),
                    "title": title,
                    "subtitle": subtitle,
                }
            )
        else:
            # Always provide at least a lightweight per-product image for the carousel.
            plant_photos.append(
                {
                    "url": product_placeholder_data_uri(title),
                    "srcset": "",
                    "sizes": "",
                    "title": title,
                    "subtitle": subtitle,
                }
            )

    if projet.culture:
        for photo in projet.culture.photos.all():
            try:
                attrs = cloudinary_img_lazy_attrs(
                    photo.image,
                    preset=CloudinaryPreset.DETAIL,
                    alt=projet.culture.nom,
                )
                plant_photos.append({
                    'url': attrs.get("src") or cloudinary_sahara_url(photo.image, preset=CloudinaryPreset.DETAIL),
                    'srcset': attrs.get("srcset", ""),
                    'sizes': attrs.get("sizes", ""),
                    'title': projet.culture.nom,
                    'subtitle': photo.description or ""
                })
            except Exception as e:
                logger.error("Erreur récupération photo", exc_info=True)
                pass

    role_ferme = role_dans_ferme(request.user.profile, projet.ferme)
    peut_creer_tache = bool(role_ferme and roles_assignables_par(role_ferme))

    # Utiliser le prefetch _taches_for_avancement au lieu d'une 2e requête séparée.
    # Le prefetch inclut select_related(assigne_a__user, assigne_par__user) et le tri voulu.
    taches_projet = getattr(projet, "_taches_for_avancement", None) or []
    taches_projet = taches_projet[:10]  # Limiter à 10 pour le template

    # taux_avancement lit _taches_for_avancement via _taches_avancement_stats() — 0 requête DB
    taux_avancement = projet.taux_avancement
    campagnes = list(projet.campagnes.select_related("campagne_precedente").all())
    derniere_campagne = campagnes[0] if campagnes else None

    # Vider le cache prefetch avant le rendu : les objets ProjetProduit ont une FK projet→ProjetProduit
    # qui crée un cycle dans le graphe d'objets. Django template context.push() traverse ce graphe
    # récursivement à chaque {% include %}/{% block %}, ce qui provoque un RecursionError.
    # Toutes les données utiles sont déjà extraites dans les variables locales (projet_produits,
    # taches_projet, campagnes, prediction…), donc vider ce cache est sans effet fonctionnel.
    projet._prefetched_objects_cache = {}

    # ── Accompagnement & Diagnostic — données pour l'onglet dédié ──────────
    # Génère les conseils agronomiques + récupère la dernière analyse BaayVision
    # pour chaque culture. Utilise le prefetch _derniere_analyse (0 requête sup.).
    from baay.services.conseils_agricoles import generer_conseils_par_stade, _stade, _STADE_LABEL
    from datetime import date as _date_today

    # Sol : récupérer la dernière analyse de sol de la ferme (1 requête)
    _sol_ferme = None
    try:
        _sol_ferme = analyses_sol[0] if analyses_sol else None
    except Exception:
        pass

    accompagnement_cultures = []
    nb_conseils_urgents = 0
    for pp in projet_produits:
        # Calcul stade phénologique
        cycle_jours = pp.produit.cycle_culture_jours or pp.produit.duree_avant_recolte or 0
        progression = 0.0
        if pp.date_semis and cycle_jours > 0:
            jours = (_date_today.today() - pp.date_semis).days
            progression = min(1.0, max(0.0, jours / cycle_jours))
        stade_label = _STADE_LABEL.get(_stade(progression), "") if pp.date_semis else ""

        # Conseils (limités aux 4 premiers pour ne pas surcharger la vue projet)
        conseils_pp = []
        try:
            conseils_pp = generer_conseils_par_stade(pp, analyse_sol=_sol_ferme)[:4]
        except Exception:
            pass

        nb_conseils_urgents += sum(
            1 for c in conseils_pp if c.priorite == 'critique'
        )

        # Dernière analyse BaayVision (prefetch _derniere_analyse)
        derniere_analyse = None
        try:
            arr = getattr(pp, '_derniere_analyse', None) or []
            derniere_analyse = arr[0] if arr else None
        except Exception:
            pass

        accompagnement_cultures.append({
            'pp': pp,
            'stade_label': stade_label,
            'conseils': conseils_pp,
            'derniere_analyse': derniere_analyse,
        })

    return render(request, 'projets/detail_projet.html', {
        'projet': projet,
        'can_view_investissements': can_view_investissements,
        'can_modify_investissements': peut_modifier_investissement(request.user.profile, projet),
        # role_ferme déjà calculé ligne ~1262 — pas de 2e requête DB
        'can_add_produit': peut_modifier_semis(request.user.profile, next(iter(projet_produits), None)) or role_ferme in ROLES_TECHNIQUES,
        'taux_avancement': taux_avancement,
        'investissements': investissements,
        'investissement_total_fcfa': investissement_total_fcfa,
        'analyses_sol': analyses_sol,
        'map_latitude': map_latitude,
        'map_longitude': map_longitude,
        'map_source': map_source,
        'map_source_label': map_source_label,
        'prediction': prediction,
        'projet_produits': projet_produits,
        'superficie_allouee_totale': superficie_allouee_totale,
        'superficie_restante': superficie_restante,
        'superficie_overallocated': superficie_overallocated,
        'ferme_superficie_totale': ferme_superficie_totale,
        'plant_photos': plant_photos,
        'taches_projet': taches_projet,
        'peut_creer_tache': peut_creer_tache,
        'campagnes': campagnes,
        'derniere_campagne': derniere_campagne,
        'peut_reprendre_campagne': projet.est_perenne and peut_modifier_projet(request.user.profile, projet),
        # Accompagnement
        'accompagnement_cultures': accompagnement_cultures,
        'nb_conseils_urgents': nb_conseils_urgents,
    })

@login_required
def liste_projets(request):
    utilisateur = request.user.profile
    base_qs = (
        projets_accessibles_qs(utilisateur)
        .select_related(
            'culture',
            'localite',
            'ferme',
            'ferme__proprietaire__user',
            'ferme__localite',
            'ferme__pays',
        )
        .prefetch_related(
            'projet_produits__produit',
            Prefetch(
                'taches',
                queryset=Tache.objects.exclude(statut='annulee'),
            ),
            Prefetch(
                'ferme__membres',
                queryset=MembreFerme.objects.select_related('utilisateur__user'),
            ),
        )
    )

    stats = base_qs.aggregate(
        total=Count('id'),
        en_cours=Count('id', filter=Q(statut='en_cours')),
        en_pause=Count('id', filter=Q(statut='en_pause')),
        termines=Count('id', filter=Q(statut__in=('fini', Projet.STATUT_CLOTURE))),
        superficie=Coalesce(Sum('superficie'), Value(Decimal('0'))),
    )

    statut_filter = (request.GET.get('statut') or 'all').strip()
    search_q = (request.GET.get('q') or '').strip()

    projets_qs = base_qs
    if statut_filter == 'termines':
        projets_qs = projets_qs.filter(statut__in=('fini', Projet.STATUT_CLOTURE))
    elif statut_filter in ('en_cours', 'en_pause', 'fini', Projet.STATUT_CLOTURE):
        projets_qs = projets_qs.filter(statut=statut_filter)

    if search_q:
        projets_qs = projets_qs.filter(
            Q(nom__icontains=search_q)
            | Q(culture__nom__icontains=search_q)
            | Q(ferme__nom__icontains=search_q)
            | Q(localite__nom__icontains=search_q)
        )

    paginator = Paginator(projets_qs.order_by('-date_lancement'), 12)
    page_number = request.GET.get('page')
    projets = paginator.get_page(page_number)

    return render(
        request,
        'projets/liste_projets.html',
        {
            'projets': projets,
            'stats': stats,
            'statut_filter': statut_filter,
            'search_q': search_q,
        },
    )


@login_required
def dashboard(request):
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)

    projets_any = projets_accessibles_qs(utilisateur).exists()
    if not utilisateur.onboarding_completed:
        if projets_any:
            utilisateur.onboarding_completed = True
            utilisateur.save(update_fields=['onboarding_completed'])
        else:
            has_any_ferme = Ferme.objects.filter(
                Q(proprietaire=utilisateur) | Q(membres__utilisateur=utilisateur)
            ).exists()
            owns_ferme = Ferme.objects.filter(proprietaire=utilisateur).exists()
            if not has_any_ferme:
                return redirect('onboarding')
            if owns_ferme:
                return redirect('onboarding')

    # --- Dispatch selon le rôle primaire ---
    # Si l'utilisateur n'est propriétaire d'aucune ferme, on l'oriente vers
    # un dashboard adapté à son rôle le plus élevé parmi ses adhésions.
    est_proprietaire = Ferme.objects.filter(proprietaire=utilisateur).exists()
    if not est_proprietaire:
        memberships = MembreFerme.objects.filter(utilisateur=utilisateur).select_related('ferme')
        roles = {m.role for m in memberships}
        if not roles:
            # Aucun rôle : page neutre via le dashboard global standard
            pass
        elif 'manager' in roles:
            return _dashboard_manager(request, utilisateur, memberships)
        elif 'technicien' in roles:
            return _dashboard_technicien(request, utilisateur, memberships)
        elif roles == {'ouvrier'}:
            return _dashboard_ouvrier(request, utilisateur, memberships)

    # --- Base querysets ---
    user_fermes = (
        Ferme.objects.filter(
            Q(proprietaire=utilisateur) | Q(membres__utilisateur=utilisateur)
        )
        .distinct()
        .select_related('proprietaire__user', 'localite', 'pays')
        .prefetch_related(
            Prefetch('membres', queryset=MembreFerme.objects.select_related('utilisateur__user'))
        )
        .annotate(
            membres_count_ann=Count('membres', distinct=True),
            projets_count_ann=Count('projets', distinct=True),
            projets_actifs_ann=Count(
                'projets',
                filter=Q(projets__statut='en_cours'),
                distinct=True,
            ),
            superficie_utilisee_ann=Sum(
                'projets__superficie',
                filter=Q(projets__statut='en_cours'),
            ),
        )
        .order_by('nom')
    )

    # Optional farm filter from GET
    selected_ferme_id = request.GET.get('ferme')
    selected_ferme = None
    if selected_ferme_id:
        try:
            selected_ferme = user_fermes.get(id=selected_ferme_id)
        except Ferme.DoesNotExist:
            pass

    # Projects queryset (optionally filtered by farm)
    projets_qs = projets_accessibles_qs(utilisateur).select_related(
        'culture',
        'localite',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
        'ferme__pays',
    ).prefetch_related(
        'projet_produits__produit',
        Prefetch(
            'taches',
            queryset=Tache.objects.exclude(statut='annulee'),
        ),
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
    )
    if selected_ferme:
        projets_qs = projets_qs.filter(ferme=selected_ferme)

    # Apply existing filters
    statut_filter = request.GET.get('statut')
    if statut_filter:
        projets_qs = projets_qs.filter(statut=statut_filter)
    culture_filter = request.GET.get('culture')
    if culture_filter:
        projets_qs = projets_qs.filter(culture__id=culture_filter)
    date_from = request.GET.get('date_from')
    if date_from:
        projets_qs = projets_qs.filter(date_lancement__gte=date_from)
    date_to = request.GET.get('date_to')
    if date_to:
        projets_qs = projets_qs.filter(date_lancement__lte=date_to)

    # --- Aggregates ---
    superficie_totale = projets_qs.aggregate(Sum('superficie'))['superficie__sum'] or 0
    rendement_total = projets_qs.aggregate(Sum('rendement_estime'))['rendement_estime__sum'] or 0
    roi_scope_projets = projets_accessibles_kpi_roi_qs(utilisateur, projets_qs)
    investissement_total = Decimal('0')
    if roi_scope_projets.exists():
        investissement_expr = investissement_montant_expr()
        inv_agg = Investissement.objects.filter(projet__in=roi_scope_projets).aggregate(
            total=Coalesce(Sum(investissement_expr), Value(Decimal('0')))
        )
        investissement_total = inv_agg['total'] or Decimal('0')

    projets_en_cours = projets_qs.filter(statut='en_cours').count()
    projets_en_pause = projets_qs.filter(statut='en_pause').count()
    projets_finis = projets_qs.filter(statut__in=("fini", Projet.STATUT_CLOTURE)).count()
    total_count = projets_qs.count()
    completion_rate = round((projets_finis / total_count) * 100) if total_count else 0

    # --- Farm-level aggregates ---
    nombre_fermes = user_fermes.count()
    total_membres = MembreFerme.objects.filter(ferme__in=user_fermes).count()

    fermes_data = []
    for ferme in user_fermes:
        f_superficie_ferme = ferme.superficie_totale or 0
        f_superficie_utilisee = ferme.superficie_utilisee_ann or 0
        f_utilisation = round(
            (float(f_superficie_utilisee) / float(f_superficie_ferme)) * 100, 1
        ) if f_superficie_ferme else 0
        fermes_data.append({
            'ferme': ferme,
            'projets_count': ferme.projets_count_ann or 0,
            'projets_actifs': ferme.projets_actifs_ann or 0,
            'superficie_ferme': f_superficie_ferme,
            'superficie_utilisee': f_superficie_utilisee,
            'membres_count': (ferme.membres_count_ann or 0) + 1,
            'utilisation_pct': f_utilisation,
        })

    # --- Global indicators ---
    projets_total_global = projets_accessibles_qs(utilisateur).count()
    avg_projets_par_ferme = round(projets_total_global / nombre_fermes, 1) if nombre_fermes else 0
    fermes_inactives = sum(1 for fd in fermes_data if fd['projets_actifs'] == 0)
    fermes_chart_data = [
        {
            'id': str(fd['ferme'].id),
            'nom': fd['ferme'].nom,
            'utilisation_pct': float(fd['utilisation_pct'] or 0),
            'superficie_ferme': float(fd['superficie_ferme'] or 0),
        }
        for fd in fermes_data
    ]

    # Farm-specific indicators
    if selected_ferme:
        f_proj = Projet.objects.filter(ferme=selected_ferme, utilisateur=utilisateur)
        f_sup = selected_ferme.superficie_totale or 0
        f_sup_u = f_proj.filter(statut='en_cours').aggregate(s=Sum('superficie'))['s'] or 0
        f_util = round((f_sup_u / f_sup) * 100, 1) if f_sup else 0
        f_mem = (selected_ferme.membres_count_ann or 0) + 1
        f_rend = f_proj.aggregate(Sum('rendement_estime'))['rendement_estime__sum'] or 0
    else:
        f_sup = f_sup_u = f_util = f_mem = f_rend = 0

    cultures = ProduitAgricole.objects.filter(projet__in=projets_accessibles_qs(utilisateur)).distinct()
    localites = Localite.objects.all().order_by('nom')

    context = get_unified_dashboard_context(request, utilisateur, selected_ferme)
    return render(request, 'projets/dashboard_unified.html', context)


@login_required
@require_GET
def dashboard_weather_api(request):
    """Météo localisée pour le cockpit (coords ferme → OpenWeather)."""
    ferme_id = (request.GET.get('ferme') or '').strip()
    if not ferme_id:
        return JsonResponse({'ok': False, 'error': 'ferme_requise'}, status=400)
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)
    if not fermes_accessibles_qs(utilisateur).filter(pk=ferme_id).exists():
        return JsonResponse({'ok': False, 'error': 'acces_refuse'}, status=403)
    return JsonResponse(get_weather_data(ferme_id))


@login_required
def profil_view(request):
    try:
        profile = request.user.profile
    except Profile.DoesNotExist:
        profile = Profile.objects.create(user=request.user)
        
    if request.method == 'POST':
        # Import local to avoid circular import if needed, though they are imported at the top
        from baay.forms import UserUpdateForm, ProfileUpdateForm
        
        user_form = UserUpdateForm(request.POST, instance=request.user)
        profile_form = ProfileUpdateForm(request.POST, instance=profile)

        if user_form.is_valid() and profile_form.is_valid():
            user_form.save()
            profile_form.save()
            messages.success(request, 'Votre profil a été mis à jour avec succès !')
            return redirect('profil')
    else:
        from baay.forms import UserUpdateForm, ProfileUpdateForm
        user_form = UserUpdateForm(instance=request.user)
        profile_form = ProfileUpdateForm(instance=profile)

    context = {
        'user_form': user_form,
        'profile_form': profile_form
    }

    return render(request, 'auth/profil.html', context)


def get_produit_agricole_details(request):
    produit_id = request.GET.get('produit_id')
    try:
        produit = ProduitAgricole.objects.get(id=produit_id)
        details = f"""
            <strong>Nom :</strong> {produit.nom}<br>
            <strong>Description :</strong> {produit.description}<br>
            <strong>Période de récolte :</strong> {produit.periode_recolte}<br>
            <strong>Rendement moyen :</strong> {produit.rendement_moyen} kg/ha<br>
        """
        return JsonResponse({'details': details})
    except ProduitAgricole.DoesNotExist:
        return JsonResponse({'details': 'Produit agricole non trouvé.'})


def collect_training_data():
    """Collect training data from projects. Requires ML dependencies."""
    if not ML_AVAILABLE:
        logger.warning("ML dependencies not available. Cannot collect training data.")
        return None
    
    projets = Projet.objects.select_related(
        'culture',
        'localite',
        'utilisateur',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
    ).prefetch_related(
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
    ).all()
    data = []

    for projet in projets:
        investissement_total = float(total_investissements_projet(projet.id))
        data.append({
            'superficie': float(projet.superficie or 0),
            'prix_par_kg': float(projet.culture.prix_par_kg or 0),
            'duree_avant_recolte': projet.culture.duree_avant_recolte or 0,
            'type_sol': projet.localite.type_sol or 'unknown',
            'conditions_meteo': projet.localite.conditions_meteo or 'unknown',
            'investissement_total': float(investissement_total),
            'rendement_estime': float(projet.rendement_estime or 0),
        })

    df = pd.DataFrame(data)
    logger.debug(f"Training data collected: {df.head()}")
    return df

def entrainer_modele():
    """Train the ML model. Requires ML dependencies."""
    if not ML_AVAILABLE:
        logger.error("ML dependencies not available. Cannot train model.")
        return None
    
    df = collect_training_data()
    if df is None or df.empty:
        logger.error("Les données d'entraînement sont vides.")
        return None
    
    logger.info(f"Données d'entraînement collectées : {df.shape[0]} lignes, {df.shape[1]} colonnes.")

    df = pd.get_dummies(df, columns=['type_sol', 'conditions_meteo'], drop_first=True)

    X = df.drop('rendement_estime', axis=1)
    y = df['rendement_estime']

    X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=0.2, random_state=42)

    param_grid = {
        'n_estimators': [50, 100, 200],
        'max_depth': [None, 10, 20, 30],
        'min_samples_split': [2, 5, 10],
        'min_samples_leaf': [1, 2, 4],
    }

    model = RandomizedSearchCV(RandomForestRegressor(random_state=42), param_grid, n_iter=10, cv=3, random_state=42)
    model.fit(X_train, y_train)

    y_pred = model.best_estimator_.predict(X_test)
    logger.info(f"Model RMSE: {mean_squared_error(y_test, y_pred, squared=False)}")

    with open('modele_rendement.pkl', 'wb') as f:
        pickle.dump(model.best_estimator_, f)

    logger.info("Optimized model saved successfully.")
    return model.best_estimator_


import hashlib
import threading

# Thread-safe model cache
_model_cache = None
_model_lock = threading.Lock()

# Expected model hash (update this after training a new model)
EXPECTED_MODEL_HASH = os.getenv('ML_MODEL_HASH', '')

def _compute_file_hash(filepath):
    """Compute SHA256 hash of a file for integrity verification."""
    sha256_hash = hashlib.sha256()
    with open(filepath, 'rb') as f:
        for byte_block in iter(lambda: f.read(4096), b''):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()

def get_model():
    """Load and cache the ML model with thread-safety and integrity validation."""
    global _model_cache
    
    # ML dependencies required for unpickling sklearn models
    if not ML_AVAILABLE:
        logger.debug("ML dependencies not available. Using fallback predictions.")
        return None
    
    if _model_cache is not None:
        return _model_cache
    
    with _model_lock:
        # Double-check after acquiring lock
        if _model_cache is not None:
            return _model_cache
        
        model_path = 'modele_rendement.pkl'
        
        try:
            # Verify model file integrity if hash is configured
            if EXPECTED_MODEL_HASH:
                actual_hash = _compute_file_hash(model_path)
                if actual_hash != EXPECTED_MODEL_HASH:
                    logger.error(
                        f"Model integrity check failed. Expected hash: {EXPECTED_MODEL_HASH[:16]}..., "
                        f"Got: {actual_hash[:16]}..."
                    )
                    return None
                logger.info("Model integrity verified successfully.")
            
            with open(model_path, 'rb') as f:
                loaded_model = pickle.load(f)
            
            # Validate the model has expected attributes
            if not hasattr(loaded_model, 'predict') or not hasattr(loaded_model, 'feature_names_in_'):
                logger.error("Loaded model is missing required attributes (predict, feature_names_in_).")
                return None
            
            _model_cache = loaded_model
            logger.info("Model loaded and cached successfully.")
            
        except FileNotFoundError:
            logger.error("Le fichier modele_rendement.pkl est introuvable.")
            return None
        except pickle.UnpicklingError as e:
            logger.error(f"Erreur lors du chargement du modèle : fichier corrompu. {e}")
            return None
        except (IOError, OSError) as e:
            logger.error(f"Erreur d'accès au fichier modèle : {e}")
            return None
        except Exception as e:
            logger.error(f"Erreur inattendue lors du chargement du modèle : {type(e).__name__}: {e}", exc_info=True)
            return None
    
    return _model_cache


def predire_rendement(projet):
    model = get_model()
    
    # Fallback mathématique (Moyenne Hectare * Superficie)
    fallback_rendement = 0
    if projet.culture and projet.culture.rendement_moyen:
        fallback_rendement = float(projet.superficie * projet.culture.rendement_moyen)

    if model is None:
        return fallback_rendement

    investissement_total = float(total_investissements_projet(projet.id))

    try:
        data = {
            'superficie': float(projet.superficie or 0),
            'prix_par_kg': float(projet.culture.prix_par_kg or 0),
            'duree_avant_recolte': projet.culture.duree_avant_recolte or 0,
            'investissement_total': float(investissement_total),
        }

        sol = f"type_sol_{projet.localite.type_sol or 'unknown'}"
        meteo = f"conditions_meteo_{projet.localite.conditions_meteo or 'unknown'}"

        columns = model.feature_names_in_
        input_data = pd.DataFrame([data], columns=columns).fillna(0)

        if sol in columns:
            input_data[sol] = 1
        if meteo in columns:
            input_data[meteo] = 1

        prediction = model.predict(input_data)[0]
        return prediction

    except KeyError as e:
        logger.error(f"Colonne manquante dans les données d'entrée : {e}")
        return 0
    except Exception as e:
        logger.error(f"Erreur lors de la prédiction : {e}", exc_info=True)
        return 0



        
@login_required
def generer_prediction(request, projet_id):
    projet = get_object_or_404(Projet.objects.select_related('ferme'), id=projet_id)
    if not peut_modifier_projet(request.user.profile, projet):
        messages.error(request, "Vous n'avez pas le droit de générer une prédiction pour ce projet.")
        return redirect('detail_projet', projet_id=projet.id)

    try:
        result = compute_previsions_for_projet(str(projet.id))
        if result["count_pp"] == 0:
            messages.warning(
                request,
                "Aucun produit lié à ce projet. Ajoutez un produit avant de générer une prédiction.",
            )
        else:
            messages.success(
                request,
                f"Prédiction générée : {result['total_min']:.0f} – {result['total_max']:.0f} kg estimés.",
            )
    except Exception as exc:
        logger.error("Erreur génération prévision projet %s : %s", projet_id, exc, exc_info=True)
        messages.error(request, "Erreur lors de la génération de la prédiction. Vérifiez les données du projet.")

    return redirect('detail_projet', projet_id=projet.id)

def evaluer_modele(model, X_test, y_test):
    y_pred = model.predict(X_test)
    rmse = np.sqrt(mean_squared_error(y_test, y_pred))
    r2 = r2_score(y_test, y_pred)
    mae = mean_absolute_error(y_test, y_pred)

    logger.info(f"Model Evaluation - RMSE: {rmse:.2f}, R²: {r2:.2f}, MAE: {mae:.2f}")
    return {'rmse': rmse, 'r2': r2, 'mae': mae}


# ===================== DASHBOARD API ENDPOINTS =====================

@login_required
@require_GET
def dashboard_stats_api(request):
    """API endpoint for dashboard statistics with filtering (including ferme)"""
    from django.core.cache import cache as _cache
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)

    # Get filter parameters
    ferme_filter = request.GET.get('ferme', '')
    statut_filter = request.GET.get('statut', '')
    culture_filter = request.GET.get('culture', '')
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')

    # Cache key — unique par utilisateur + filtres actifs (TTL 90s)
    _cache_key = (
        f"dash_stats:{utilisateur.pk}:{ferme_filter}:{statut_filter}:"
        f"{culture_filter}:{date_from}:{date_to}"
    )
    _cached = _cache.get(_cache_key)
    if _cached is not None:
        return JsonResponse(_cached)
    
    # Resolve selected farm
    user_fermes = (
        Ferme.objects.filter(
            Q(proprietaire=utilisateur) | Q(membres__utilisateur=utilisateur)
        )
        .distinct()
        .select_related('localite', 'pays', 'proprietaire__user')
        .prefetch_related(
            Prefetch('membres', queryset=MembreFerme.objects.select_related('utilisateur__user'))
        )
        .annotate(
            membres_count_ann=Count('membres', distinct=True),
            projets_count_ann=Count('projets', distinct=True),
            projets_actifs_ann=Count(
                'projets',
                filter=Q(projets__statut='en_cours'),
                distinct=True,
            ),
            superficie_utilisee_ann=Sum(
                'projets__superficie',
                filter=Q(projets__statut='en_cours'),
            ),
        )
    )
    selected_ferme = None
    if ferme_filter:
        try:
            selected_ferme = user_fermes.get(id=ferme_filter)
        except Ferme.DoesNotExist:
            pass

    projets = (
        projets_accessibles_qs(utilisateur)
        .select_related(
        'culture',
        'localite',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
        )
        .prefetch_related(
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
        )
        .annotate(
            tasks_total=Count(
                "taches",
                filter=~Q(taches__statut="annulee"),
                distinct=True,
            ),
            tasks_done=Count(
                "taches",
                filter=Q(taches__statut="terminee"),
                distinct=True,
            ),
        )
    )
    if selected_ferme:
        projets = projets.filter(ferme=selected_ferme)
    
    # Apply filters
    if statut_filter:
        projets = projets.filter(statut=statut_filter)
    if culture_filter:
        projets = projets.filter(culture__id=culture_filter)
    if date_from:
        projets = projets.filter(date_lancement__gte=date_from)
    if date_to:
        projets = projets.filter(date_lancement__lte=date_to)
    
    # Calculate statistics
    superficie_totale = projets.aggregate(Sum('superficie'))['superficie__sum'] or Decimal('0')
    rendement_total = projets.aggregate(Sum('rendement_estime'))['rendement_estime__sum'] or Decimal('0')
    
    # Investissements agrégés — uniquement sur les projets « propriétaire / staff » (sensibles).
    roi_scope_projets = projets_accessibles_kpi_roi_qs(utilisateur, projets)
    investissement_total = Decimal('0')
    if roi_scope_projets.exists():
        investissement_expr = investissement_montant_expr()
        inv_agg = Investissement.objects.filter(projet__in=roi_scope_projets).aggregate(
            total=Coalesce(Sum(investissement_expr), Value(Decimal('0')))
        )
        investissement_total = inv_agg['total'] or Decimal('0')

    # Projects by status — une seule requête d'agrégation au lieu de 4 COUNT séparés
    proj_agg = projets.aggregate(
        total=Count('id'),
        en_cours=Count('id', filter=Q(statut='en_cours')),
        en_pause=Count('id', filter=Q(statut='en_pause')),
        finis=Count('id', filter=Q(statut__in=('fini', Projet.STATUT_CLOTURE))),
    )
    total_count = proj_agg['total']
    projets_en_cours = proj_agg['en_cours']
    projets_en_pause = proj_agg['en_pause']
    projets_finis = proj_agg['finis']
    completion_rate = round((projets_finis / total_count) * 100) if total_count else 0
    projets_par_statut = list(projets.values('statut').annotate(count=Count('id')))

    # Projects by culture
    projets_par_culture = list(projets.values('culture__nom').annotate(
        count=Count('id'),
        superficie=Sum('superficie'),
        rendement=Sum('rendement_estime')
    ))
    
    # Monthly trends (last 12 months)
    monthly_data = list(projets.annotate(
        month=TruncMonth('date_lancement')
    ).values('month').annotate(
        count=Count('id'),
        superficie=Sum('superficie'),
        rendement=Sum('rendement_estime')
    ).order_by('month'))
    
    # Convert Decimal to float for JSON serialization
    def decimal_to_float(obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return obj

    # Farm-level aggregates
    nombre_fermes = user_fermes.count()
    total_membres = MembreFerme.objects.filter(ferme__in=user_fermes).count()

    fermes_data = []
    for ferme in user_fermes.order_by('nom'):
        f_superficie_ferme = float(ferme.superficie_totale or 0)
        f_superficie_utilisee = float(ferme.superficie_utilisee_ann or 0)
        f_utilisation = round((f_superficie_utilisee / f_superficie_ferme) * 100, 1) if f_superficie_ferme else 0
        fermes_data.append({
            'id': str(ferme.id),
            'nom': ferme.nom,
            'projets_count': ferme.projets_count_ann or 0,
            'projets_actifs': ferme.projets_actifs_ann or 0,
            'superficie_ferme': f_superficie_ferme,
            'superficie_utilisee': f_superficie_utilisee,
            'membres_count': (ferme.membres_count_ann or 0) + 1,
            'utilisation_pct': f_utilisation,
        })

    fermes_inactives = sum(1 for fd in fermes_data if fd['projets_actifs'] == 0)

    # Farm-specific KPIs when a farm is selected
    ferme_kpis = None
    if selected_ferme:
        f_proj = Projet.objects.filter(ferme=selected_ferme, utilisateur=utilisateur)
        f_sup = float(selected_ferme.superficie_totale or 0)
        f_sup_u = float(f_proj.filter(statut='en_cours').aggregate(s=Sum('superficie'))['s'] or 0)
        f_util = round((f_sup_u / f_sup) * 100, 1) if f_sup else 0
        f_mem = (selected_ferme.membres_count_ann or 0) + 1
        f_rend_agg = f_proj.aggregate(Sum('rendement_estime'))[
            'rendement_estime__sum'
        ] or Decimal('0')
        f_rend = decimal_to_float(f_rend_agg)
        ferme_kpis = {
            'id': str(selected_ferme.id),
            'nom': selected_ferme.nom,
            'description': selected_ferme.description or '',
            'localite': selected_ferme.localite.nom if selected_ferme.localite else '',
            'pays': selected_ferme.pays.nom if selected_ferme.pays else '',
            'superficie': f_sup,
            'superficie_utilisee': f_sup_u,
            'utilisation': f_util,
            'membres': f_mem,
            'rendement': f_rend,
        }

    # Projects list for DOM update
    projets_iter = list(projets)
    allowed_fin_ids = [
        p.id for p in projets_iter if peut_voir_kpi_roi_projet(utilisateur, p)
    ]
    fin_map = calculer_kpis_financiers_par_projet(allowed_fin_ids)

    projets_list = []
    for p in projets_iter:
        row = {
            'id': str(p.id),
            'nom': p.nom,
            'statut': p.statut,
            'culture_id': str(p.culture.id) if p.culture else '',
            'culture_nom': p.culture.nom if p.culture else 'N/A',
            'superficie': float(p.superficie) if p.superficie else 0,
            'rendement_estime': float(p.rendement_estime) if p.rendement_estime else 0,
            'date_lancement': p.date_lancement.strftime('%Y-%m-%d') if p.date_lancement else '',
            'ferme_nom': p.ferme.nom if p.ferme else '',
        }
        row.update(
            dashboard_services.mobile_project_kpis_payload_fast(
                p,
                include_financial=peut_voir_kpi_roi_projet(utilisateur, p),
                financial_kpis=fin_map.get(str(p.id)),
                tasks_total=getattr(p, "tasks_total", 0) or 0,
                tasks_done=getattr(p, "tasks_done", 0) or 0,
            )
        )
        projets_list.append(row)

    cockpit = dashboard_services.cockpit_payload(projets, roi_scope_projets)

    data = {
        'superficie_totale': decimal_to_float(superficie_totale),
        'rendement_total': decimal_to_float(rendement_total),
        'investissement_total': decimal_to_float(investissement_total),
        'nb_projets': total_count,
        'projets_en_cours': projets_en_cours,
        'projets_en_pause': projets_en_pause,
        'projets_finis': projets_finis,
        'completion_rate': completion_rate,
        'projets_par_statut': projets_par_statut,
        'projets_par_culture': [
            {
                'culture': p['culture__nom'],
                'count': p['count'],
                'superficie': decimal_to_float(p['superficie']),
                'rendement': decimal_to_float(p['rendement'])
            } for p in projets_par_culture
        ],
        'monthly_trends': [
            {
                'month': p['month'].strftime('%Y-%m') if p['month'] else None,
                'count': p['count'],
                'superficie': decimal_to_float(p['superficie']),
                'rendement': decimal_to_float(p['rendement'])
            } for p in monthly_data
        ],
        'nombre_fermes': nombre_fermes,
        'total_membres': total_membres,
        'fermes_data': fermes_data,
        'fermes_inactives': fermes_inactives,
        'selected_ferme': ferme_kpis,
        'projets_list': projets_list,
        'quick_stats': cockpit['quick_stats'],
        'finance_monthly': cockpit['finance_monthly'],
        'invest_by_category': cockpit['invest_by_category'],
    }

    _cache.set(_cache_key, data, timeout=90)
    return JsonResponse(data)


@login_required
@require_GET
def dashboard_projets_api(request):
    """API endpoint for projects list with search and pagination"""
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)
    
    search = request.GET.get('search', '')
    statut = request.GET.get('statut', '')
    sort_by = request.GET.get('sort', '-date_lancement')
    page = int(request.GET.get('page', 1))
    per_page = int(request.GET.get('per_page', 10))
    
    projets = (
        projets_accessibles_qs(utilisateur)
        .select_related(
        'culture',
        'localite',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
        )
        .prefetch_related(
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
        'previsions',
        )
        .annotate(
            tasks_total=Count(
                "taches",
                filter=~Q(taches__statut="annulee"),
                distinct=True,
            ),
            tasks_done=Count(
                "taches",
                filter=Q(taches__statut="terminee"),
                distinct=True,
            ),
        )
    )
    
    if search:
        projets = projets.filter(nom__icontains=search)
    if statut:
        projets = projets.filter(statut=statut)
    
    # Sorting
    valid_sorts = ['date_lancement', '-date_lancement', 'superficie', '-superficie', 
                   'rendement_estime', '-rendement_estime', 'nom', '-nom']
    if sort_by in valid_sorts:
        projets = projets.order_by(sort_by)
    
    # Pagination
    total = projets.count()
    start = (page - 1) * per_page
    end = start + per_page
    projets_page = projets[start:end]
    
    projets_page_list = list(projets_page)
    allowed_fin_ids = [
        p.id for p in projets_page_list if peut_voir_kpi_roi_projet(utilisateur, p)
    ]
    fin_map = calculer_kpis_financiers_par_projet(allowed_fin_ids)

    projets_data = []
    for p in projets_page_list:
        prevision = get_prevision_affichee_projet(p)
        prediction = prevision.rendement_estime_min if prevision else None
        can_fin_kpis = peut_voir_kpi_roi_projet(utilisateur, p)

        item = {
            'id': str(p.id),
            'nom': p.nom,
            'statut': p.statut,
            'culture': p.culture.nom if p.culture else None,
            'localite': p.localite.nom if p.localite else None,
            'superficie': float(p.superficie) if p.superficie else 0,
            'rendement_estime': float(p.rendement_estime) if p.rendement_estime else 0,
            'prediction': prediction,
            'date_lancement': p.date_lancement.strftime('%Y-%m-%d') if p.date_lancement else None,
        }
        item.update(
            dashboard_services.mobile_project_kpis_payload_fast(
                p,
                include_financial=can_fin_kpis,
                financial_kpis=fin_map.get(str(p.id)),
                tasks_total=getattr(p, "tasks_total", 0) or 0,
                tasks_done=getattr(p, "tasks_done", 0) or 0,
            )
        )
        projets_data.append(item)
    
    return JsonResponse({
        'projets': projets_data,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': (total + per_page - 1) // per_page
    })


@login_required
@require_GET 
def dashboard_filters_api(request):
    """API endpoint to get available filter options"""
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)
    
    # Get unique cultures for this user's projects
    cultures = list(ProduitAgricole.objects.filter(
        projet__in=projets_accessibles_qs(utilisateur)
    ).distinct().values('id', 'nom'))
    
    # Get status options
    statuts = [
        {'value': 'en_cours', 'label': 'En cours'},
        {'value': 'en_pause', 'label': 'En pause'},
        {'value': 'fini', 'label': 'Fini'},
        {'value': Projet.STATUT_CLOTURE, 'label': 'Clôturé'},
    ]
    
    return JsonResponse({
        'cultures': [{'id': str(c['id']), 'nom': c['nom']} for c in cultures],
        'statuts': statuts
    })


@login_required
def update_projet_statut_api(request, projet_id):
    """API endpoint to update project status"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        data = json.loads(request.body)
        nouveau_statut = data.get('statut')
        
        if nouveau_statut not in ['en_cours', 'en_pause', 'fini', Projet.STATUT_CLOTURE]:
            return JsonResponse({'error': 'Invalid status'}, status=400)
        
        projet = get_object_or_404(Projet.objects.select_related('ferme'), id=projet_id)
        if not peut_modifier_projet(request.user.profile, projet):
            return JsonResponse({'error': 'Accès refusé.'}, status=403)
        projet.statut = nouveau_statut
        projet.save(update_fields=['statut'])

        return JsonResponse({
            'success': True,
            'projet_id': str(projet.id),
            'nouveau_statut': nouveau_statut
        })
    except ValidationError as exc:
        err_msg = "; ".join(exc.messages) if getattr(exc, "messages", None) else str(exc)
        return JsonResponse({"success": False, "error": err_msg}, status=400)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON in request body.'}, status=400)
    except Projet.DoesNotExist:
        return JsonResponse({'error': 'Project not found.'}, status=404)
    except (ValueError, TypeError) as e:
        logger.warning(f"Invalid data in update_projet_statut_api: {e}")
        return JsonResponse({'error': 'Invalid data provided.'}, status=400)
    except Exception as e:
        logger.error(f"Error in update_projet_statut_api: {type(e).__name__}: {e}", exc_info=True)
        return JsonResponse({'error': 'An error occurred processing your request.'}, status=500)


@login_required
def api_projet_creer(request):
    """API endpoint for quick project creation from the dashboard modal."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)

    try:
        nom = request.POST.get('nom', '').strip()
        culture_id = request.POST.get('culture')
        superficie = request.POST.get('superficie')
        localite_id = request.POST.get('localite')
        date_lancement = request.POST.get('date_lancement')
        ferme_id = request.POST.get('ferme')

        if not all([nom, culture_id, superficie, localite_id, date_lancement, ferme_id]):
            return JsonResponse({'error': 'Tous les champs obligatoires doivent être remplis.'}, status=400)

        culture = get_object_or_404(ProduitAgricole, id=culture_id)
        localite = get_object_or_404(Localite, id=localite_id)
        ferme = fermes_accessibles_qs(utilisateur).filter(id=ferme_id).first()
        if not ferme:
            return JsonResponse({'error': 'Ferme introuvable ou accès refusé.'}, status=403)
        if not peut_creer_projet(utilisateur, ferme):
            return JsonResponse({'error': 'Votre rôle ne permet pas de créer un projet dans cette ferme.'}, status=403)

        projet = Projet.objects.create(
            nom=nom,
            ferme=ferme,
            culture=culture,
            superficie=superficie,
            localite=localite,
            date_lancement=date_lancement,
            utilisateur=utilisateur,
            statut='en_cours',
        )

        return JsonResponse({
            'success': True,
            'project_id': str(projet.id),
            'message': 'Projet créé avec succès.'
        })
    except Exception as e:
        logger.error(f"Error in api_projet_creer: {type(e).__name__}: {e}", exc_info=True)
        return JsonResponse({'error': "Une erreur est survenue lors de la création du projet."}, status=500)


@login_required
def api_projet_bulk_delete(request):
    """API endpoint for bulk project deletion."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    try:
        data = json.loads(request.body)
        ids = data.get('ids', [])
        if not ids:
            return JsonResponse({'error': 'Aucun identifiant fourni.'}, status=400)

        utilisateur = request.user.profile
        projets_a_supprimer = [
            projet.id
            for projet in Projet.objects.filter(id__in=ids).select_related('ferme')
            if peut_supprimer_projet(utilisateur, projet)
        ]
        deleted, _ = Projet.objects.filter(id__in=projets_a_supprimer).delete()

        return JsonResponse({
            'success': True,
            'deleted_count': deleted
        })
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON in request body.'}, status=400)
    except Exception as e:
        logger.error(f"Error in api_projet_bulk_delete: {type(e).__name__}: {e}", exc_info=True)
        return JsonResponse({'error': 'An error occurred processing your request.'}, status=500)


# ============ SEMIS (Sowing/Products) Management Views ============
# Now integrated with projects - semis are managed as products within projects

@login_required
def liste_semis(request):
    """List all project products (sowings) for the current user"""
    try:
        utilisateur = request.user.profile
    except Profile.DoesNotExist:
        utilisateur = Profile.objects.create(user=request.user)
    
    # Get filter parameters
    statut_filter = request.GET.get('statut', '')
    culture_filter = request.GET.get('culture', '')
    search_query = request.GET.get('q', '')
    
    # Base queryset - get all products in user's projects
    projet_produits = ProjetProduit.objects.filter(
        projet__in=projets_accessibles_qs(utilisateur)
    ).select_related('produit', 'projet')
    
    # Apply filters
    if statut_filter:
        projet_produits = projet_produits.filter(projet__statut=statut_filter)
    
    if culture_filter:
        projet_produits = projet_produits.filter(produit_id=culture_filter)
    
    if search_query:
        projet_produits = projet_produits.filter(produit__nom__icontains=search_query)
    
    # Pagination
    paginator = Paginator(projet_produits, 12)
    page = request.GET.get('page', 1)
    semis = paginator.get_page(page)
    
    # Get available cultures for filter dropdown
    cultures = ProduitAgricole.objects.filter(
        projet_produits__projet__in=projets_accessibles_qs(utilisateur)
    ).distinct()
    
    # Statistics
    stats = {
        'total': projet_produits.count(),
        'en_cours': projet_produits.filter(projet__statut='en_cours').count(),
        'en_pause': projet_produits.filter(projet__statut='en_pause').count(),
        'finis': projet_produits.filter(
            projet__statut__in=("fini", Projet.STATUT_CLOTURE)
        ).count(),
    }
    
    context = {
        'semis': semis,
        'cultures': cultures,
        'stats': stats,
        'current_statut': statut_filter,
        'current_culture': culture_filter,
        'search_query': search_query,
    }
    
    return render(request, 'semis/liste_semis.html', context)


@login_required
def creer_semis(request):
    """Redirect to create project - products are now added within projects"""
    messages.info(request, "Les semis sont maintenant geres au niveau des projets. Creez un nouveau projet pour ajouter des produits.")
    return redirect('creer_projet')


@login_required
def modifier_semis(request, semis_id):
    """Edit a project product's sowing/harvest details"""
    projet_produit = get_object_or_404(
        ProjetProduit.objects.select_related('projet__ferme'),
        id=semis_id,
    )
    if not peut_modifier_semis(request.user.profile, projet_produit):
        messages.error(request, "Vous n'avez pas le droit de modifier ce semis.")
        return redirect('detail_projet', projet_id=projet_produit.projet.id)

    if request.method == 'POST':
        form = ProjetProduitForm(request.POST, request.FILES, instance=projet_produit)
        if form.is_valid():
            form.save()
            messages.success(request, 'Informations mises à jour avec succès.')
            return redirect('detail_semis', semis_id=projet_produit.id)
    else:
        form = ProjetProduitForm(instance=projet_produit)

    return render(request, 'semis/modifier_semis.html', {
        'form': form,
        'semis': projet_produit,
        'projet_produit': projet_produit
    })


@login_required
def detail_semis(request, semis_id):
    """View details of a project product"""
    projet_produit = get_object_or_404(
        ProjetProduit.objects.select_related(
            'produit', 'projet', 'projet__utilisateur',
            'projet__ferme', 'projet__localite',
        ),
        id=semis_id,
    )
    if not peut_voir_semis(request.user.profile, projet_produit):
        messages.error(request, "Vous n'avez pas accès à ce semis.")
        return redirect('liste_semis')

    from baay.views_plant_vision import _get_analyse_panel_context
    from baay.services.conseils_agricoles import generer_conseils_par_stade

    # Récupérer l'analyse de sol la plus récente de la ferme (optionnel)
    analyse_sol = None
    try:
        analyse_sol = (
            projet_produit.projet.ferme
            .historiques_sol
            .order_by('-date_mesure')
            .first()
        )
    except Exception:
        pass

    # Génération des conseils agronomiques contextualisés
    conseils_agricoles = []
    try:
        conseils_agricoles = generer_conseils_par_stade(projet_produit, analyse_sol=analyse_sol)
    except Exception:
        logger.exception("Erreur génération conseils agricoles pour %s", semis_id)

    ctx = _get_analyse_panel_context(request, projet_produit)
    ctx.update({
        'semis': projet_produit,
        'projet_produit': projet_produit,
        'conseils_agricoles': conseils_agricoles,
        'analyse_sol': analyse_sol,
    })
    return render(request, 'semis/detail_semis.html', ctx)


@login_required
def supprimer_semis(request, semis_id):
    """Remove a product from a project"""
    projet_produit = get_object_or_404(
        ProjetProduit.objects.select_related('projet__ferme'),
        id=semis_id,
    )
    if not peut_supprimer_semis(request.user.profile, projet_produit):
        messages.error(request, "Vous n'avez pas le droit de supprimer ce semis.")
        return redirect('detail_projet', projet_id=projet_produit.projet.id)

    projet_id = projet_produit.projet.id

    if request.method == 'POST':
        projet_produit.delete()
        messages.success(request, 'Produit retire du projet avec succes!')
        return redirect('detail_projet', projet_id=projet_id)

    return render(request, 'semis/confirmer_suppression_semis.html', {
        'semis': projet_produit,
        'projet_produit': projet_produit
    })


@login_required
def update_semis_statut(request, semis_id):
    """Quick update - redirects to project status since products inherit project status"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        projet_produit = get_object_or_404(
            ProjetProduit.objects.select_related('projet__ferme'),
            id=semis_id,
        )
        if not peut_voir_semis(request.user.profile, projet_produit):
            return JsonResponse({'error': 'Accès refusé.'}, status=403)
        
        # Return project status info
        return JsonResponse({
            'success': True,
            'projet_produit_id': str(projet_produit.id),
            'projet_statut': projet_produit.projet.statut,
            'message': 'Le statut est gere au niveau du projet'
        })
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Error in update_semis_statut: {e}", exc_info=True)
        return JsonResponse({'error': 'An error occurred'}, status=500)


@login_required
@require_POST
def update_etat_vegetatif(request, semis_id):
    """
    HTMX endpoint — met à jour l'état végétatif d'un ProjetProduit (1–5).
    Répond avec le fragment HTML du widget mis à jour (hx-swap: outerHTML).
    Déclenche automatiquement le recalcul de la prévision via le signal post_save.
    """
    pp = get_object_or_404(
        ProjetProduit.objects.select_related('projet__ferme', 'produit'),
        id=semis_id,
    )
    if not peut_modifier_semis(request.user.profile, pp):
        return HttpResponseForbidden("Accès refusé.")

    try:
        val = int(request.POST.get('etat_vegetatif', ''))
        if val not in range(1, 6):
            raise ValueError
    except (ValueError, TypeError):
        return HttpResponseBadRequest("Valeur invalide (1–5 attendu).")

    pp.etat_vegetatif = val
    pp.save(update_fields=['etat_vegetatif'])   # déclenche le signal → recalcul prévision

    # Réponse HTMX : on retourne le widget mis à jour
    return render(
        request,
        'projets/partials/_etat_vegetatif_widget.html',
        {'pp': pp},
    )


# ===== FERME VIEWS =====

@login_required
def liste_fermes(request):
    """List all farms the user owns or is a member of."""
    from django.db.models import Count

    profile = request.user.profile
    ferme_annotations = {
        'projets_count': Count('projets', distinct=True),
        'membres_count': Count('membres', distinct=True),
    }
    fermes_proprietaire = (
        Ferme.objects.filter(proprietaire=profile)
        .select_related('pays', 'localite')
        .annotate(**ferme_annotations)
    )
    fermes_membre = (
        Ferme.objects.filter(membres__utilisateur=profile)
        .exclude(proprietaire=profile)
        .select_related('pays', 'localite')
        .annotate(**ferme_annotations)
        .distinct()
    )
    return render(request, 'fermes/liste_fermes.html', {
        'fermes_proprietaire': fermes_proprietaire,
        'fermes_membre': fermes_membre,
    })


@login_required
def creer_ferme(request):
    if request.method == 'POST':
        form = FermeForm(request.POST, request.FILES)
        if form.is_valid():
            ferme = form.save(commit=False)
            ferme.proprietaire = request.user.profile
            ferme.save()
            messages.success(request, "Ferme créée avec succès.")
            if not request.user.profile.onboarding_completed:
                return redirect('onboarding')
            return redirect('detail_ferme', ferme_id=ferme.id)
    else:
        form = FermeForm()
    breadcrumbs = [
        ("Mes fermes", reverse('liste_fermes')),
        ("Nouvelle ferme", None),
    ]
    return render(request, 'fermes/creer_ferme.html', {'form': form, 'breadcrumbs': breadcrumbs})


@login_required
def detail_ferme(request, ferme_id):
    ferme = get_object_or_404(Ferme, id=ferme_id)
    is_proprietaire = ferme.proprietaire == request.user.profile
    membership = ferme.membres.filter(utilisateur=request.user.profile).first()
    is_membre = membership is not None
    can_manage_members = is_proprietaire or (
        membership is not None and membership.peut_gerer_membres
    )
    if not is_proprietaire and not is_membre:
        messages.error(request, "Vous n'avez pas accès à cette ferme.")
        return redirect('liste_fermes')

    projets = ferme.projets.select_related('culture', 'localite').order_by('-date_lancement')
    projets_count = projets.count()
    projets_en_cours = projets.filter(statut='en_cours').count()
    membres = ferme.membres.select_related('utilisateur__user')
    membres_count = membres.count()
    demandes_acces = ferme.demandes_acces.filter(statut='en_attente').select_related('utilisateur__user') if is_proprietaire else []
    historiques_sol = (
        HistoriqueSol.objects.filter(ferme=ferme)
        .select_related('culture_precedente')
        .order_by('-date_mesure')[:10]
    )
    suggestion_sol = suggerer_semis_saison_suivante(ferme_id)
    from baay.models import StockIntrant, StockRecolte
    from baay.permissions import peut_modifier_inventaire
    from baay.services.inventory_service import stocks_en_alerte, volume_total_recoltes

    inventory_alertes = stocks_en_alerte(ferme)
    inventory_alertes_count = len(inventory_alertes)
    inventory_alertes_preview = inventory_alertes[:3]
    inventory_alertes_more = max(0, inventory_alertes_count - len(inventory_alertes_preview))
    intrants_count = StockIntrant.objects.filter(ferme=ferme).count()
    recoltes_count = StockRecolte.objects.filter(ferme=ferme).count()
    volume_recoltes = volume_total_recoltes(ferme)

    breadcrumbs = [
        ("Mes fermes", reverse('liste_fermes')),
        (ferme.nom, None),
    ]
    ferme_ct = ContentType.objects.get_for_model(Ferme)
    commentaires_ferme = Commentaire.objects.filter(
        content_type=ferme_ct, object_id=ferme.pk
    ).select_related("auteur__user")
    return render(request, 'fermes/detail_ferme.html', {
        'ferme': ferme,
        'projets': projets,
        'projets_count': projets_count,
        'projets_en_cours': projets_en_cours,
        'membres': membres,
        'membres_count': membres_count,
        'demandes_acces': demandes_acces,
        'is_proprietaire': is_proprietaire,
        'is_membre': is_membre,
        'can_manage_members': can_manage_members,
        'historiques_sol': historiques_sol,
        'suggestion_sol': suggestion_sol,
        'inventory_alertes_count': inventory_alertes_count,
        'inventory_alertes_preview': inventory_alertes_preview,
        'inventory_alertes_more': inventory_alertes_more,
        'intrants_count': intrants_count,
        'recoltes_count': recoltes_count,
        'volume_recoltes': volume_recoltes,
        'peut_modifier_inventaire': peut_modifier_inventaire(request.user.profile, ferme),
        'breadcrumbs': breadcrumbs,
        'commentaires': commentaires_ferme,
        'ct_id': ferme_ct.pk,
        'object_id': ferme.pk,
    })


@login_required
@require_POST
def regenerer_code_acces_ferme(request, ferme_id):
    """Régénère le code d'accès (propriétaire uniquement), en cas de fuite de l'ancien code."""
    ferme = get_object_or_404(Ferme, id=ferme_id, proprietaire=request.user.profile)
    ferme.regenerate_code_acces()
    messages.success(
        request,
        "Un nouveau code d'accès a été généré. L'ancien code ne permet plus de nouvelles demandes.",
    )
    return redirect('detail_ferme', ferme_id=ferme.id)


@login_required
def modifier_ferme(request, ferme_id):
    ferme = get_object_or_404(Ferme, id=ferme_id, proprietaire=request.user.profile)
    if request.method == 'POST':
        form = FermeForm(request.POST, request.FILES, instance=ferme)
        if form.is_valid():
            form.save()
            messages.success(request, "Ferme modifiée avec succès.")
            return redirect('detail_ferme', ferme_id=ferme.id)
    else:
        form = FermeForm(instance=ferme)
    return render(request, 'fermes/modifier_ferme.html', {'form': form, 'ferme': ferme})


@login_required
def supprimer_ferme(request, ferme_id):
    ferme = get_object_or_404(Ferme, id=ferme_id, proprietaire=request.user.profile)
    if request.method == 'POST':
        ferme.delete()
        messages.success(request, "Ferme supprimée avec succès.")
        return redirect('liste_fermes')
    return render(request, 'fermes/supprimer_ferme.html', {'ferme': ferme})


@login_required
def ajouter_membre_ferme(request, ferme_id):
    ferme = get_object_or_404(Ferme, id=ferme_id)
    is_proprietaire = ferme.proprietaire == request.user.profile
    membership = ferme.membres.filter(utilisateur=request.user.profile).first()
    can_manage_members = is_proprietaire or (
        membership is not None and membership.peut_gerer_membres
    )
    if not can_manage_members:
        messages.error(request, "Vous n'avez pas le droit d'ajouter des membres à cette ferme.")
        return redirect('detail_ferme', ferme_id=ferme.id)

    if request.method == 'POST':
        form = MembreFermeForm(request.POST, ferme=ferme, can_delegate_members=is_proprietaire)
        if form.is_valid():
            profile = form.cleaned_data['username']
            membre, created = MembreFerme.objects.get_or_create(
                ferme=ferme,
                utilisateur=profile,
                defaults={
                    'role': form.cleaned_data['role'],
                    'peut_gerer_membres': form.cleaned_data.get('peut_gerer_membres', False),
                    'date_expiration': form.cleaned_data.get('date_expiration'),
                }
            )
            if not created:
                messages.info(request, f"{profile.user.username} est déjà membre de la ferme.")
                return redirect('detail_ferme', ferme_id=ferme.id)
            messages.success(request, f"{profile.user.username} ajouté à la ferme.")
            membre_email = profile.user.email
            if membre_email:
                _send_mail_safe(
                    subject=f"Vous avez été ajouté à la ferme {ferme.nom}",
                    message=(
                        f"Bonjour {profile.user.username},\n\n"
                        f"{request.user.get_full_name() or request.user.username} vous a ajouté comme {membre.get_role_display()} "
                        f"à la ferme {ferme.nom}.\n"
                        f"Connectez-vous à Andd Baay pour y accéder."
                    ),
                    recipient_list=[membre_email],
                )
            return redirect('detail_ferme', ferme_id=ferme.id)
    else:
        form = MembreFermeForm(ferme=ferme, can_delegate_members=is_proprietaire)
    return render(request, 'fermes/ajouter_membre.html', {
        'form': form,
        'ferme': ferme,
        'is_proprietaire': is_proprietaire,
        'can_manage_members': can_manage_members,
    })


@login_required
def retirer_membre_ferme(request, ferme_id, membre_id):
    ferme = get_object_or_404(Ferme, id=ferme_id, proprietaire=request.user.profile)
    membre = get_object_or_404(MembreFerme, id=membre_id, ferme=ferme)
    if membre.utilisateur_id == ferme.proprietaire_id:
        messages.error(request, "Le propriétaire ne peut pas être retiré de la ferme.")
        return redirect('detail_ferme', ferme_id=ferme.id)
    if request.method == 'POST':
        username = membre.utilisateur.user.username
        membre.delete()
        messages.success(request, f"{username} retiré de la ferme.")
        return redirect('detail_ferme', ferme_id=ferme.id)
    return render(request, 'fermes/retirer_membre.html', {'membre': membre, 'ferme': ferme})


def _send_mail_safe(subject, message, recipient_list):
    """Envoie un email en loggant les erreurs SMTP au lieu de les masquer silencieusement."""
    if not recipient_list:
        return
    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=recipient_list,
            fail_silently=False,
        )
    except Exception as exc:
        logger.warning("Échec d'envoi d'email à %s: %s", recipient_list, exc)


@login_required
def demander_acces_ferme(request):
    profile = request.user.profile
    if request.method == 'POST':
        form = DemandeAccesFermeForm(request.POST, user_profile=profile)
        if form.is_valid():
            window_start = timezone.now() - timedelta(hours=24)
            recent_count = DemandeAccesFerme.objects.filter(
                utilisateur=profile,
                date_demande__gte=window_start,
            ).count()
            if recent_count >= 5:
                messages.error(request, "Vous avez atteint la limite de demandes d'accès (5 par 24h). Réessayez plus tard.")
                return redirect('demander_acces_ferme')
            ferme = form.cleaned_data['code']
            ferme.refresh_from_db()
            try:
                demande = create_demande_acces_ferme(ferme, profile)
            except ValidationError as exc:
                messages.error(
                    request,
                    next(iter(exc.messages), "Impossible d'enregistrer cette demande."),
                )
                return redirect('demander_acces_ferme')
            proprietaire_email = ferme.proprietaire.user.email
            if proprietaire_email:
                _send_mail_safe(
                    subject=f"Demande d'accès à la ferme {ferme.nom}",
                    message=(
                        f"{request.user.get_full_name() or request.user.username} demande à rejoindre votre ferme {ferme.nom}.\n\n"
                        f"Code utilisé : {demande.code}\n"
                        f"Connectez-vous à Andd Baay pour approuver ou refuser cette demande."
                    ),
                    recipient_list=[proprietaire_email],
                )
            messages.success(request, "Votre demande a été envoyée au propriétaire de la ferme.")
            return redirect('liste_fermes')
    else:
        form = DemandeAccesFermeForm(user_profile=profile)
    return render(request, 'fermes/demander_acces.html', {'form': form})


@login_required
@require_POST
def traiter_demande_acces_ferme(request, ferme_id, demande_id, action):
    ferme = get_object_or_404(Ferme, id=ferme_id, proprietaire=request.user.profile)
    demande = get_object_or_404(DemandeAccesFerme, id=demande_id, ferme=ferme, statut='en_attente')
    demandeur_username = demande.utilisateur.user.username
    if action == 'approuver':
        if ferme.membres.filter(utilisateur=demande.utilisateur).exists():
            demande.statut = 'refusee'
            demande.date_traitement = timezone.now()
            demande.save()
            messages.warning(
                request,
                "Cet utilisateur est déjà membre de cette ferme ; la demande a été clôturée.",
            )
            return redirect('detail_ferme', ferme_id=ferme.id)
        valid_roles = {'manager', 'technicien', 'ouvrier'}
        role = request.POST.get('role', 'ouvrier')
        if role not in valid_roles:
            role = 'ouvrier'
        peut_gerer_membres = bool(request.POST.get('peut_gerer_membres'))
        transition_demande_acces(
            demande.id,
            'approuvee',
            role=role,
            peut_gerer_membres=peut_gerer_membres,
        )
        messages.success(request, f"{demandeur_username} a été ajouté à la ferme.")
    elif action == 'refuser':
        transition_demande_acces(demande.id, 'refusee')
        messages.info(request, f"Demande de {demandeur_username} refusée.")
    else:
        messages.error(request, "Action invalide.")
        return redirect('detail_ferme', ferme_id=ferme.id)
    return redirect('detail_ferme', ferme_id=ferme.id)


# ============================================================
# TÂCHES — gestion hiérarchique
# ============================================================

def _fermes_de_lutilisateur(profile):
    """Toutes les fermes où l'utilisateur est propriétaire ou membre."""
    return Ferme.objects.filter(
        Q(proprietaire=profile) | Q(membres__utilisateur=profile)
    ).distinct()


@login_required
def taches_liste(request):
    """Liste des tâches.
    - Propriétaire / Manager / Technicien : voient toutes les tâches des fermes
      où ils sont membres, plus celles qu'ils ont reçues.
    - Ouvrier : ne voit que les tâches qui lui sont assignées.
    Filtres GET : ?ferme=<id>&statut=<...>&assigne=mes|recues|toutes
    """
    profile = request.user.profile
    fermes_user = _fermes_de_lutilisateur(profile)

    # Détermine si l'utilisateur n'est qu'ouvrier (sans rôle supérieur ailleurs)
    roles_utilisateur = set()
    for ferme in fermes_user:
        roles_utilisateur.add(role_dans_ferme(profile, ferme))
    est_uniquement_ouvrier = roles_utilisateur and roles_utilisateur.issubset({'ouvrier'})

    if est_uniquement_ouvrier:
        taches = Tache.objects.filter(assigne_a=profile)
    else:
        taches = Tache.objects.filter(
            Q(ferme__in=fermes_user) & (
                Q(assigne_a=profile) | Q(assigne_par=profile) |
                Q(ferme__proprietaire=profile) |
                Q(ferme__membres__utilisateur=profile,
                  ferme__membres__role__in=['manager', 'technicien'])
            )
        ).distinct()

    # Filtres
    ferme_id = request.GET.get('ferme')
    if ferme_id:
        taches = taches.filter(ferme_id=ferme_id)
    statut = request.GET.get('statut')
    if statut:
        taches = taches.filter(statut=statut)
    assigne = request.GET.get('assigne')
    if assigne == 'mes':
        taches = taches.filter(assigne_a=profile)
    elif assigne == 'recues':
        taches = taches.filter(assigne_par=profile)

    taches = taches.select_related(
        'ferme', 'projet', 'assigne_a__user', 'assigne_par__user'
    ).order_by('statut', 'date_echeance', '-date_creation')

    # Compteurs par statut (sur le scope déjà filtré par ferme/role)
    base_qs = Tache.objects.filter(assigne_a=profile) if est_uniquement_ouvrier else \
        Tache.objects.filter(ferme__in=fermes_user).filter(
            Q(assigne_a=profile) | Q(assigne_par=profile) |
            Q(ferme__proprietaire=profile) |
            Q(ferme__membres__utilisateur=profile,
              ferme__membres__role__in=['manager', 'technicien'])
        ).distinct()
    if ferme_id:
        base_qs = base_qs.filter(ferme_id=ferme_id)
    compteurs = {
        'a_faire': base_qs.filter(statut='a_faire').count(),
        'en_cours': base_qs.filter(statut='en_cours').count(),
        'terminee': base_qs.filter(statut='terminee').count(),
        'annulee': base_qs.filter(statut='annulee').count(),
    }

    # Peut-il créer une tâche dans au moins une ferme ?
    peut_creer = any(
        roles_assignables_par(role_dans_ferme(profile, f))
        for f in fermes_user
    )

    return render(request, 'taches/liste.html', {
        'taches': taches,
        'fermes': fermes_user,
        'compteurs': compteurs,
        'filtre_ferme': ferme_id or '',
        'filtre_statut': statut or '',
        'filtre_assigne': assigne or '',
        'est_uniquement_ouvrier': est_uniquement_ouvrier,
        'peut_creer': peut_creer,
        'STATUT_CHOICES': Tache.STATUT_CHOICES,
    })


@login_required
def creer_tache(request, ferme_id=None):
    """Création d'une tâche dans une ferme. Le rôle de l'auteur conditionne
    les assignés possibles (cf. TacheForm)."""
    profile = request.user.profile
    fermes_user = _fermes_de_lutilisateur(profile)

    # Si la ferme n'est pas précisée, redirige vers une page de sélection
    # ou prend la première ferme où l'utilisateur peut créer des tâches.
    ferme = None
    if ferme_id:
        ferme = get_object_or_404(fermes_user, id=ferme_id)
    else:
        for f in fermes_user:
            if roles_assignables_par(role_dans_ferme(profile, f)):
                ferme = f
                break
        if ferme is None:
            messages.error(request, "Vous n'avez aucune ferme dans laquelle créer des tâches.")
            return redirect('taches_liste')

    role = role_dans_ferme(profile, ferme)
    if not roles_assignables_par(role):
        messages.error(request, "Votre rôle ne vous permet pas de créer des tâches dans cette ferme.")
        return redirect('taches_liste')

    if request.method == 'POST':
        form = TacheForm(request.POST, ferme=ferme, auteur=profile)
        if form.is_valid():
            tache = form.save(commit=False)
            tache.ferme = ferme
            tache.assigne_par = profile
            tache.save()
            messages.success(request, f"Tâche « {tache.titre} » créée et assignée à {tache.assigne_a.user.username}.")
            _notifier_creation_tache(tache, request.user)
            return redirect('tache_detail', tache_id=tache.id)
    else:
        form = TacheForm(ferme=ferme, auteur=profile)

    fermes_pour_creation = [
        f
        for f in fermes_user
        if roles_assignables_par(role_dans_ferme(profile, f))
    ]

    return render(request, 'taches/creer.html', {
        'form': form,
        'ferme': ferme,
        'fermes': fermes_user,
        'fermes_pour_creation': fermes_pour_creation,
        'plusieurs_fermes_pour_creation': len(fermes_pour_creation) > 1,
        'role': role,
    })


@login_required
def tache_detail(request, tache_id):
    profile = request.user.profile
    tache = get_object_or_404(
        Tache.objects.select_related('ferme', 'projet', 'assigne_a__user', 'assigne_par__user'),
        id=tache_id,
    )

    if not peut_voir_tache(profile, tache):
        messages.error(request, "Vous n'avez pas accès à cette tâche.")
        return redirect('taches_liste')

    peut_changer_statut = peut_changer_statut_tache(profile, tache)
    peut_supprimer = peut_supprimer_tache(profile, tache)

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'changer_statut' and peut_changer_statut:
            form = TacheStatutForm(request.POST)
            if form.is_valid():
                ancien_statut = tache.statut
                tache.statut = form.cleaned_data['statut']
                commentaire = form.cleaned_data.get('commentaire_retour', '').strip()
                if commentaire:
                    tache.commentaire_retour = commentaire
                if tache.statut == 'terminee' and ancien_statut != 'terminee':
                    tache.date_terminee = timezone.now()
                    _notifier_tache_terminee(tache, request.user)
                elif tache.statut != 'terminee':
                    tache.date_terminee = None
                tache.save()
                messages.success(request, f"Statut mis à jour : {tache.get_statut_display()}.")
                return redirect('tache_detail', tache_id=tache.id)
        elif action == 'supprimer' and peut_supprimer:
            titre = tache.titre
            tache.delete()
            messages.info(request, f"Tâche « {titre} » supprimée.")
            return redirect('taches_liste')
        else:
            messages.error(request, "Action non autorisée.")
            return redirect('tache_detail', tache_id=tache.id)

    statut_form = TacheStatutForm(initial={'statut': tache.statut})
    tache_ct = ContentType.objects.get_for_model(Tache)
    commentaires_tache = Commentaire.objects.filter(
        content_type=tache_ct, object_id=tache.pk
    ).select_related("auteur__user")
    return render(request, 'taches/detail.html', {
        'tache': tache,
        'statut_form': statut_form,
        'peut_changer_statut': peut_changer_statut,
        'peut_supprimer': peut_supprimer,
        'commentaires': commentaires_tache,
        'ct_id': tache_ct.pk,
        'object_id': tache.pk,
    })


def _notifier_creation_tache(tache, auteur_user):
    email = tache.assigne_a.user.email
    if not email:
        return
    _send_mail_safe(
        subject=f"Nouvelle tâche : {tache.titre}",
        message=(
            f"Bonjour {tache.assigne_a.user.username},\n\n"
            f"{auteur_user.get_full_name() or auteur_user.username} vous a assigné une nouvelle tâche "
            f"dans la ferme {tache.ferme.nom}.\n\n"
            f"Titre      : {tache.titre}\n"
            f"Priorité   : {tache.get_priorite_display()}\n"
            f"Échéance   : {tache.date_echeance or 'aucune'}\n"
            f"Projet     : {tache.projet.nom if tache.projet else '—'}\n\n"
            f"{tache.description}\n\n"
            f"Connectez-vous à Andd Baay pour la consulter."
        ),
        recipient_list=[email],
    )


# ============================================================
# DASHBOARDS PAR RÔLE
# ============================================================

def _dashboard_manager(request, utilisateur, memberships):
    """Dashboard du manager : vue ferme(s) — projets, membres, tâches."""
    ordered_ids = []
    seen = set()
    for m in memberships:
        if m.role == 'manager' and m.ferme_id not in seen:
            ordered_ids.append(m.ferme_id)
            seen.add(m.ferme_id)
    if not ordered_ids:
        for m in memberships:
            if m.ferme_id not in seen:
                ordered_ids.append(m.ferme_id)
                seen.add(m.ferme_id)

    fermes_qs = (
        Ferme.objects.filter(id__in=ordered_ids)
        .select_related('proprietaire__user', 'localite', 'pays')
        .prefetch_related(
            Prefetch('membres', queryset=MembreFerme.objects.select_related('utilisateur__user'))
        )
        .annotate(membres_n=Count('membres', distinct=True))
    )
    fermes_map = {f.id: f for f in fermes_qs}
    fermes_managees = [fermes_map[i] for i in ordered_ids if i in fermes_map]

    selected_id = request.GET.get('ferme')
    selected = None
    if selected_id:
        selected = next((f for f in fermes_managees if str(f.id) == selected_id), None)
    if selected is None and fermes_managees:
        selected = fermes_managees[0]

    projets = Projet.objects.filter(ferme=selected).select_related(
        'culture',
        'localite',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
    ).prefetch_related(
        'projet_produits__produit',
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
    ).order_by('-date_lancement')

    projets_actifs = projets.filter(statut='en_cours').count()
    projets_finis = projets.filter(statut__in=("fini", Projet.STATUT_CLOTURE)).count()
    projets_pause = projets.filter(statut='en_pause').count()
    superficie_totale = projets.aggregate(s=Sum('superficie'))['s'] or 0
    superficie_active = projets.filter(statut='en_cours').aggregate(s=Sum('superficie'))['s'] or 0
    superficie_ferme = selected.superficie_totale or 0
    utilisation_pct = round((float(superficie_active) / float(superficie_ferme)) * 100, 1) if superficie_ferme else 0
    nombre_membres = (getattr(selected, 'membres_n', None) or 0) + 1

    context = get_unified_dashboard_context(request, utilisateur, selected, farms_qs=fermes_qs)
    return render(request, 'projets/dashboard_unified.html', context)


def _dashboard_technicien(request, utilisateur, memberships):
    """Dashboard technicien : focus sur l'évolution des cultures et produits."""
    ordered_ids = []
    seen = set()
    for m in memberships:
        if m.ferme_id not in seen:
            ordered_ids.append(m.ferme_id)
            seen.add(m.ferme_id)

    fermes_qs = (
        Ferme.objects.filter(id__in=ordered_ids)
        .select_related('proprietaire__user', 'localite', 'pays')
        .prefetch_related(
            Prefetch('membres', queryset=MembreFerme.objects.select_related('utilisateur__user'))
        )
    )
    fermes_map = {f.id: f for f in fermes_qs}
    fermes_user = [fermes_map[i] for i in ordered_ids if i in fermes_map]

    selected_id = request.GET.get('ferme')
    selected = None
    if selected_id:
        selected = next((f for f in fermes_user if str(f.id) == selected_id), None)
    if selected is None and fermes_user:
        selected = fermes_user[0]

    projets = Projet.objects.filter(ferme=selected).select_related(
        'culture',
        'localite',
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
    ).prefetch_related(
        'projet_produits__produit',
        'previsions',
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
    ).order_by('-date_lancement')

    today = timezone.now().date()
    projets_data = []
    for p in projets:
        jours_ecoules = (today - p.date_lancement).days if p.date_lancement else 0
        cycle = getattr(p.culture, 'duree_cycle_jours', None) or 120
        progression = max(0, min(100, round((jours_ecoules / cycle) * 100))) if cycle else 0
        prevision = get_prevision_affichee_projet(p)
        projets_data.append({
            'projet': p,
            'jours_ecoules': jours_ecoules,
            'progression': progression,
            'prevision': prevision,
        })

    nb_projets_actifs = projets.filter(statut='en_cours').count()
    cultures_distinctes = projets.values('culture__nom').distinct().count()

    # Prochaines récoltes (basé sur PrevisionRecolte si dispo, sinon date_lancement + cycle)
    recoltes_a_venir = []
    for d in projets_data[:15]:
        prev = d['prevision']
        if prev and prev.date_recolte_prevue and prev.date_recolte_prevue >= today:
            recoltes_a_venir.append({'projet': d['projet'], 'date': prev.date_recolte_prevue})
    recoltes_a_venir.sort(key=lambda r: r['date'])
    recoltes_a_venir = recoltes_a_venir[:6]

    # Tâches du technicien (créées + reçues) sur cette ferme
    mes_taches = Tache.objects.filter(
        ferme=selected
    ).filter(Q(assigne_a=utilisateur) | Q(assigne_par=utilisateur)).select_related(
        'assigne_a__user', 'assigne_par__user', 'projet'
    ).order_by('statut', '-date_creation')[:10]

    context = get_unified_dashboard_context(request, utilisateur, selected, farms_qs=fermes_user)
    return render(request, 'projets/dashboard_unified.html', context)


def _dashboard_ouvrier(request, utilisateur, memberships):
    """Dashboard ouvrier : uniquement ses tâches."""
    today_d = timezone.now().date()
    taches = Tache.objects.filter(assigne_a=utilisateur).select_related(
        'ferme',
        'ferme__proprietaire__user',
        'ferme__localite',
        'projet',
        'assigne_par__user',
    ).prefetch_related(
        Prefetch(
            'ferme__membres',
            queryset=MembreFerme.objects.select_related('utilisateur__user'),
        ),
    ).order_by('statut', 'date_echeance', '-date_creation')

    a_faire = taches.filter(statut='a_faire')
    en_cours = taches.filter(statut='en_cours')
    terminees = taches.filter(statut='terminee')[:5]
    en_retard = taches.filter(
        statut__in=['a_faire', 'en_cours'],
        date_echeance__isnull=False,
        date_echeance__lt=today_d,
    ).count()

    ordered_ids = []
    seen = set()
    for m in memberships:
        if m.ferme_id not in seen:
            ordered_ids.append(m.ferme_id)
            seen.add(m.ferme_id)
    fermes_qs = (
        Ferme.objects.filter(id__in=ordered_ids)
        .select_related('proprietaire__user', 'localite', 'pays')
        .prefetch_related(
            Prefetch('membres', queryset=MembreFerme.objects.select_related('utilisateur__user'))
        )
    )
    fermes_map = {f.id: f for f in fermes_qs}
    fermes_display = [fermes_map[i] for i in ordered_ids if i in fermes_map]

    context = get_unified_dashboard_context(request, utilisateur, farms_qs=fermes_display)
    return render(request, 'projets/dashboard_unified.html', context)


def _notifier_tache_terminee(tache, executant_user):
    if not tache.assigne_par:
        return
    email = tache.assigne_par.user.email
    if not email:
        return
    _send_mail_safe(
        subject=f"Tâche terminée : {tache.titre}",
        message=(
            f"Bonjour {tache.assigne_par.user.username},\n\n"
            f"{executant_user.get_full_name() or executant_user.username} a marqué la tâche "
            f"« {tache.titre} » (ferme {tache.ferme.nom}) comme terminée.\n\n"
            f"{('Commentaire : ' + tache.commentaire_retour) if tache.commentaire_retour else ''}"
        ),
        recipient_list=[email],
    )


# ──────────────────────────────────────────────────────────────────────────────
# Messagerie (Messaging)
# ──────────────────────────────────────────────────────────────────────────────

MESSAGERIE_MESSAGES_INITIAL = 50
MESSAGERIE_MESSAGES_PAGE = 40


def _messagerie_conversation_tail(conversation, limit):
    part_pref = Prefetch(
        'conversation__participations',
        ParticipationConversation.objects.select_related('profile'),
    )
    msg_base = (
        Message.objects.filter(conversation=conversation)
        .select_related('expediteur__user', 'reply_to__expediteur__user', 'conversation')
        .prefetch_related('lu_par', 'reactions', part_pref)
    )
    total = msg_base.count()
    tail = list(msg_base.order_by('-date_envoi', '-id')[:limit])
    tail.reverse()
    has_older = total > len(tail) if tail else False
    oldest_id = tail[0].id if tail else None
    return tail, has_older, oldest_id


def _messagerie_mark_incoming_read(conversation, profile):
    messages_non_lus = list(
        Message.objects.filter(conversation=conversation)
        .exclude(lu_par=profile)
        .exclude(expediteur=profile)
    )
    if not messages_non_lus:
        return
    channel_layer = get_channel_layer()
    group_name = f"conversation_{str(conversation.id)}"
    max_dt = max(m.date_envoi for m in messages_non_lus)
    for msg in messages_non_lus:
        msg.lu_par.add(profile)
    bump_participation_last_read(conversation.id, profile.id, max_dt)
    for msg in messages_non_lus:
        async_to_sync(channel_layer.group_send)(
            group_name,
            build_read_receipt_event_v1(
                msg.id, profile.id, conversation.id
            ),
        )
        _send_inbox_update(channel_layer, conversation, msg)


def _membres_ferme_communs(profile):
    """Retourne les profils avec lesquels l'utilisateur partage au moins une ferme."""
    ferme_ids = list(fermes_accessibles_qs(profile).values_list('id', flat=True))
    membre_ids = set(
        MembreFerme.objects.filter(ferme_id__in=ferme_ids)
        .values_list('utilisateur_id', flat=True)
    )
    # Inclure les propriétaires des fermes accessibles
    proprietaire_ids = set(
        Ferme.objects.filter(id__in=ferme_ids)
        .values_list('proprietaire_id', flat=True)
    )
    tous = membre_ids | proprietaire_ids
    tous.discard(profile.id)
    return Profile.objects.filter(id__in=tous).select_related('user').order_by('user__username')


def _messagerie_conv_data_for_profile(profile):
    """Liste des conversations pour la barre latérale messagerie."""
    unread_rows = (
        Message.objects.filter(conversation__participants=profile)
        .exclude(expediteur=profile)
        .exclude(lu_par=profile)
        .values('conversation_id')
        .annotate(nb=Count('id'))
    )
    unread_by_conv = {str(r['conversation_id']): r['nb'] for r in unread_rows}

    last_msg_subquery = (
        Message.objects.filter(conversation_id=OuterRef('pk'))
        .order_by('-date_envoi')
        .values('id')[:1]
    )

    conv_qs = (
        Conversation.objects.filter(participants=profile)
        .annotate(last_message_pk=Subquery(last_msg_subquery))
        .order_by('-dernier_message')
        .prefetch_related(
            Prefetch('participants', queryset=Profile.objects.select_related('user'))
        )
    )

    conversations = list(conv_qs)
    conv_ids = [c.last_message_pk for c in conversations if c.last_message_pk]
    last_by_id = {}
    if conv_ids:
        last_by_id = {
            m.id: m
            for m in Message.objects.filter(pk__in=conv_ids).select_related('expediteur__user')
        }

    conv_data = []
    online_threshold = timezone.now() - timedelta(minutes=5)
    for conv in conversations:
        dernier = last_by_id.get(conv.last_message_pk) if conv.last_message_pk else None
        non_lus = unread_by_conv.get(str(conv.id), 0)
        autres = [p for p in conv.participants.all() if p.id != profile.id]
        if conv.sujet:
            titre = conv.sujet
        elif len(autres) == 1:
            titre = autres[0].user.username
        else:
            titre = f"Groupe ({len(autres) + 1})"
        avatar_source = titre.strip() or "C"
        avatar_initial = avatar_source[0].upper()
        is_online = bool(dernier and dernier.date_envoi >= online_threshold)
        conv_data.append({
            'conv': conv,
            'titre': titre,
            'autres': autres,
            'dernier': dernier,
            'non_lus': non_lus,
            'avatar_initial': avatar_initial,
            'is_online': is_online,
        })
    return conv_data


@login_required
def messagerie_inbox(request):
    """Liste des conversations de l'utilisateur."""
    profile = ensure_profile_for_user(request.user)
    base_template = 'base_mini.html' if request.GET.get('mini') == 'true' else 'base.html'

    resp = render(request, 'messagerie/inbox.html', {
        'conv_data': _messagerie_conv_data_for_profile(profile),
        'profile': profile,
        'base_template': base_template,
        'is_mini': request.GET.get('mini') == 'true',
        'active_conversation_id': None,
    })
    if settings.DEBUG:
        try:
            from django.db import connection

            resp.headers["X-DB-Queries"] = str(len(getattr(connection, "queries", []) or []))
        except Exception:
            pass
    return resp


def _conversation_title_for_profile(conversation, profile):
    autres = [p for p in conversation.participants.all() if p.id != profile.id]
    if conversation.sujet:
        return conversation.sujet
    if len(autres) == 1:
        return autres[0].user.username
    return f"Groupe ({len(autres) + 1})"


def _send_inbox_update(channel_layer, conversation, message_obj):
    participants = list(conversation.participants.all())
    online_threshold = timezone.now() - timedelta(minutes=5)
    for participant in participants:
        titre = _conversation_title_for_profile(conversation, participant)
        preview_sender = message_obj.expediteur.user.get_full_name() or message_obj.expediteur.user.username
        preview_content = message_obj.contenu or "Piece jointe"
        preview = f"{preview_sender}: {preview_content}"
        # Eventual consistency: avoid per-participant unread counts on send.
        # Non-sender gets +1 estimate, sender gets 0.
        unread_delta = 0 if participant.id == message_obj.expediteur_id else 1
        event_payload = build_inbox_update_event_v1_light(
            conversation_id=conversation.id,
            titre=titre,
            preview=preview,
            date_envoi=message_obj.date_envoi,
            unread_delta=unread_delta,
            is_online=bool(message_obj.date_envoi and message_obj.date_envoi >= online_threshold),
        )
        async_to_sync(channel_layer.group_send)(f"inbox_{participant.id}", event_payload)


@login_required
def derniere_conversation(request):
    """Redirige vers la conversation la plus récente (ou inbox si aucune)."""
    profile = ensure_profile_for_user(request.user)
    last_conv = (
        Conversation.objects.filter(participants=profile)
        .order_by('-dernier_message')
        .first()
    )
    if last_conv:
        url = reverse('conversation_detail', kwargs={'conversation_id': last_conv.id})
    else:
        url = reverse('messagerie_inbox')
    if request.GET.get('mini') == 'true':
        url += '?mini=true'
    return redirect(url)


@login_required
def conversation_detail(request, conversation_id):
    """Affiche les messages d'une conversation et permet d'envoyer un message."""
    profile = ensure_profile_for_user(request.user)

    conversation = get_object_or_404(
        Conversation.objects.prefetch_related(
            Prefetch(
                'participants',
                queryset=Profile.objects.select_related('user'),
            ),
            Prefetch(
                'participations',
                ParticipationConversation.objects.select_related('profile'),
            ),
        ),
        id=conversation_id,
        participants=profile,
    )

    if request.method == 'POST':
        contenu = request.POST.get('contenu', '').strip()
        reply_to_id = request.POST.get('reply_to', '').strip()
        piece_jointe = request.FILES.get('piece_jointe')
        client_message_id_raw = request.POST.get('client_message_id', '').strip()
        client_message_id = None
        if client_message_id_raw:
            try:
                client_message_id = uuid.UUID(client_message_id_raw)
            except ValueError:
                return JsonResponse({'error': 'client_message_id invalide'}, status=400)
        if contenu or piece_jointe:
            reply_to = None
            if reply_to_id:
                try:
                    reply_to = Message.objects.get(conversation=conversation, id=reply_to_id)
                except Message.DoesNotExist:
                    pass
            msg = None
            created = False
            if client_message_id is not None:
                msg = Message.objects.filter(
                    conversation=conversation,
                    expediteur=profile,
                    client_message_id=client_message_id,
                ).first()
            if msg is None:
                try:
                    msg = Message.objects.create(
                        conversation=conversation,
                        expediteur=profile,
                        contenu=contenu,
                        piece_jointe=piece_jointe,
                        reply_to=reply_to,
                        client_message_id=client_message_id,
                    )
                    created = True
                except IntegrityError:
                    msg = Message.objects.filter(
                        conversation=conversation,
                        expediteur=profile,
                        client_message_id=client_message_id,
                    ).first()
                    created = False
                    if msg is None:
                        raise
            msg.lu_par.add(profile)
            if created:
                conversation.dernier_message = msg.date_envoi
                conversation.save(update_fields=['dernier_message'])

            # Broadcast via WebSocket
            channel_layer = get_channel_layer()
            group_name = f"conversation_{str(conversation.id)}"
            event_data = build_message_event_v1(
                Message.objects.select_related('conversation').prefetch_related(
                    'lu_par',
                    Prefetch(
                        'conversation__participations',
                        ParticipationConversation.objects.select_related('profile'),
                    ),
                ).get(pk=msg.pk)
            )
            if created:
                async_to_sync(channel_layer.group_send)(group_name, event_data)
                _send_inbox_update(channel_layer, conversation, msg)

            if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.headers.get('accept') == 'application/json':
                return JsonResponse(event_data)

            return redirect('conversation_detail', conversation_id=conversation.id)

    _messagerie_mark_incoming_read(conversation, profile)

    messages_list, has_older_messages, oldest_loaded_message_id = (
        _messagerie_conversation_tail(conversation, MESSAGERIE_MESSAGES_INITIAL)
    )

    autres = [p for p in conversation.participants.all() if p.id != profile.id]
    titre = conversation.sujet or (autres[0].user.username if autres else 'Conversation')

    base_template = 'base_mini.html' if request.GET.get('mini') == 'true' else 'base.html'
    is_mini = request.GET.get('mini') == 'true'

    if _htmx_request(request):
        template = 'messagerie/_conversation_view.html'
        context = {
            'conversation': conversation,
            'messages_list': messages_list,
            'titre': titre,
            'autres': autres,
            'profile': profile,
            'is_mini': is_mini,
            'has_older_messages': has_older_messages,
            'oldest_loaded_message_id': oldest_loaded_message_id,
        }
    elif is_mini:
        template = 'messagerie/conversation.html'
        context = {
            'conversation': conversation,
            'messages_list': messages_list,
            'titre': titre,
            'autres': autres,
            'profile': profile,
            'base_template': base_template,
            'is_mini': is_mini,
            'has_older_messages': has_older_messages,
            'oldest_loaded_message_id': oldest_loaded_message_id,
        }
    else:
        template = 'messagerie/inbox.html'
        context = {
            'conv_data': _messagerie_conv_data_for_profile(profile),
            'conversation': conversation,
            'messages_list': messages_list,
            'titre': titre,
            'autres': autres,
            'profile': profile,
            'base_template': base_template,
            'is_mini': False,
            'active_conversation_id': conversation.id,
            'has_older_messages': has_older_messages,
            'oldest_loaded_message_id': oldest_loaded_message_id,
        }

    resp = render(request, template, context)
    if settings.DEBUG:
        try:
            from django.db import connection

            resp.headers["X-DB-Queries"] = str(len(getattr(connection, "queries", []) or []))
        except Exception:
            pass
    return resp


@login_required
@require_GET
def conversation_context_fragment(request, conversation_id):
    """Fragment HTMX : charge le panneau de contexte (droite) pour une discussion."""
    profile = ensure_profile_for_user(request.user)
    conversation = get_object_or_404(
        Conversation.objects.select_related('ferme', 'ferme__localite', 'ferme__pays').prefetch_related(
            Prefetch('participants', queryset=Profile.objects.select_related('user')),
            Prefetch('messages', queryset=Message.objects.exclude(piece_jointe='').order_by('-date_envoi')[:9])
        ),
        id=conversation_id,
        participants=profile,
    )
    autres = [p for p in conversation.participants.all() if p.id != profile.id]
    titre = conversation.sujet or (autres[0].user.username if autres else 'Détails')

    resp = render(request, 'messagerie/_conversation_context.html', {
        'conversation': conversation,
        'titre': titre,
        'profile': profile,
    })
    if settings.DEBUG:
        try:
            from django.db import connection
            resp.headers["X-DB-Queries"] = str(len(getattr(connection, "queries", []) or []))
        except Exception:
            pass
    return resp


@login_required
@require_GET
def conversation_messages_older(request, conversation_id):
    """Fragment HTMX : charge un lot de messages plus anciens (scroll vers le haut)."""
    profile = ensure_profile_for_user(request.user)
    conversation = get_object_or_404(
        Conversation.objects.filter(participants=profile),
        id=conversation_id,
    )
    before_raw = request.GET.get('before', '').strip()
    if not before_raw:
        return HttpResponse('')
    anchor = Message.objects.filter(id=before_raw, conversation=conversation).first()
    if anchor is None:
        return HttpResponse('')
    try:
        limit = int(request.GET.get('limit', str(MESSAGERIE_MESSAGES_PAGE)))
    except ValueError:
        limit = MESSAGERIE_MESSAGES_PAGE
    limit = max(1, min(limit, 80))

    part_pref = Prefetch(
        'conversation__participations',
        ParticipationConversation.objects.select_related('profile'),
    )
    older_qs = (
        Message.objects.filter(conversation=conversation)
        .filter(
            Q(date_envoi__lt=anchor.date_envoi)
            | (Q(date_envoi=anchor.date_envoi) & Q(pk__lt=anchor.pk))
        )
        .select_related('expediteur__user', 'reply_to__expediteur__user', 'conversation')
        .prefetch_related('lu_par', 'reactions', part_pref)
        .order_by('-date_envoi', '-id')[:limit]
    )
    older_messages = list(reversed(list(older_qs)))
    if not older_messages:
        return HttpResponse('')

    first = older_messages[0]
    chunk_has_more = Message.objects.filter(conversation=conversation).filter(
        Q(date_envoi__lt=first.date_envoi)
        | (Q(date_envoi=first.date_envoi) & Q(pk__lt=first.pk))
    ).exists()

    is_mini = request.GET.get('mini') == '1'
    return render(
        request,
        'messagerie/_messages_older_batch.html',
        {
            'conversation': conversation,
            'profile': profile,
            'older_messages': older_messages,
            'chunk_has_more': chunk_has_more,
            'next_before_id': first.id,
            'is_mini': is_mini,
        },
    )


@login_required
@require_GET
def api_conversation_sync(request, conversation_id):
    """
    Return conversation messages since an optional timestamp for reconnect catch-up.
    Query param:
      - since: ISO datetime; returns messages with date_envoi > since
    """
    profile = ensure_profile_for_user(request.user)
    conversation = get_object_or_404(
        Conversation.objects.filter(participants=profile),
        id=conversation_id,
    )
    since_raw = request.GET.get('since', '').strip()
    part_pref = Prefetch(
        'conversation__participations',
        ParticipationConversation.objects.select_related('profile'),
    )
    messages_qs = (
        Message.objects.filter(conversation=conversation)
        .select_related('expediteur__user', 'reply_to__expediteur__user', 'conversation')
        .prefetch_related('lu_par', part_pref)
    )
    if since_raw:
        try:
            since_dt = datetime.fromisoformat(since_raw.replace("Z", "+00:00"))
            if timezone.is_naive(since_dt):
                since_dt = timezone.make_aware(since_dt, timezone=dt_timezone.utc)
            messages_qs = messages_qs.filter(date_envoi__gt=since_dt)
        except ValueError:
            return JsonResponse({'error': 'Parametre since invalide'}, status=400)

    messages_data = [build_message_event_v1(msg) for msg in messages_qs.order_by('date_envoi', 'id')]
    resp = JsonResponse({'type': 'chat_sync_v1', 'messages': messages_data})
    if settings.DEBUG:
        try:
            from django.db import connection

            resp.headers["X-DB-Queries"] = str(len(getattr(connection, "queries", []) or []))
        except Exception:
            pass
    return resp


@login_required
def nouvelle_conversation(request):
    """Crée une nouvelle conversation avec un ou plusieurs membres."""
    try:
        profile = request.user.profile
    except Profile.DoesNotExist:
        profile = Profile.objects.create(user=request.user)

    membres = _membres_ferme_communs(profile)

    if request.method == 'POST':
        participant_ids = request.POST.getlist('participants')
        sujet = request.POST.get('sujet', '').strip()
        contenu = request.POST.get('contenu', '').strip()

        if not participant_ids:
            messages.error(request, "Veuillez sélectionner au moins un destinataire.")
            return render(request, 'messagerie/nouvelle_conversation.html', {
                'membres': membres,
                'sujet': sujet,
                'contenu': contenu,
            })

        if not contenu:
            messages.error(request, "Veuillez saisir un message.")
            return render(request, 'messagerie/nouvelle_conversation.html', {
                'membres': membres,
                'sujet': sujet,
                'contenu': contenu,
            })

        # Vérifier que tous les participants sont bien des membres communs
        ids_valides = set(str(m.id) for m in membres) | {str(profile.id)}
        if not set(participant_ids).issubset(ids_valides):
            messages.error(request, "Sélection invalide.")
            return redirect('nouvelle_conversation')

        # Si conversation 1:1 existe déjà, réutiliser
        if len(participant_ids) == 1:
            autre_id = participant_ids[0]
            existante = (
                Conversation.objects.annotate(nb=Count('participants'))
                .filter(nb=2, participants=profile)
                .filter(participants=autre_id)
                .first()
            )
            if existante:
                msg = Message.objects.create(
                    conversation=existante,
                    expediteur=profile,
                    contenu=contenu,
                )
                msg.lu_par.add(profile)
                channel_layer = get_channel_layer()
                msg_for_event = (
                    Message.objects.select_related(
                        "conversation",
                        "expediteur__user",
                        "reply_to__expediteur__user",
                    )
                    .prefetch_related(
                        "lu_par",
                        Prefetch(
                            "conversation__participations",
                            ParticipationConversation.objects.select_related("profile"),
                        ),
                    )
                    .get(pk=msg.pk)
                )
                async_to_sync(channel_layer.group_send)(
                    f"conversation_{str(existante.id)}",
                    build_message_event_v1(msg_for_event),
                )
                _send_inbox_update(channel_layer, existante, msg)
                return redirect('conversation_detail', conversation_id=existante.id)

        conv = Conversation.objects.create(sujet=sujet or '')
        conv.participants.add(profile, *list(Profile.objects.filter(id__in=participant_ids)))
        msg = Message.objects.create(
            conversation=conv,
            expediteur=profile,
            contenu=contenu,
        )
        msg.lu_par.add(profile)
        channel_layer = get_channel_layer()
        msg_for_event = (
            Message.objects.select_related(
                "conversation",
                "expediteur__user",
                "reply_to__expediteur__user",
            )
            .prefetch_related(
                "lu_par",
                Prefetch(
                    "conversation__participations",
                    ParticipationConversation.objects.select_related("profile"),
                ),
            )
            .get(pk=msg.pk)
        )
        async_to_sync(channel_layer.group_send)(
            f"conversation_{str(conv.id)}",
            build_message_event_v1(msg_for_event),
        )
        _send_inbox_update(channel_layer, conv, msg)
        return redirect('conversation_detail', conversation_id=conv.id)

    return render(request, 'messagerie/nouvelle_conversation.html', {
        'membres': membres,
    })


@login_required
@require_GET
def api_projet_weather(request, projet_id):
    """Météo temps réel (OpenWeather) pour la ferme du projet."""
    profile = ensure_profile_for_user(request.user)
    projet = get_object_or_404(
        Projet.objects.select_related("ferme", "ferme__localite", "localite"),
        id=projet_id,
    )
    if not peut_voir_projet(profile, projet):
        return JsonResponse({"ok": False, "error": "forbidden"}, status=403)

    # Same fallback chain as detail_projet view
    if projet.ferme.latitude is not None and projet.ferme.longitude is not None:
        lat, lon = float(projet.ferme.latitude), float(projet.ferme.longitude)
    elif projet.localite_id and projet.localite.latitude is not None and projet.localite.longitude is not None:
        lat, lon = float(projet.localite.latitude), float(projet.localite.longitude)
    else:
        lat, lon = 14.497401, -14.452362

    return JsonResponse(get_weather_by_coords(lat, lon))


@login_required
@require_GET
def api_messages_non_lus(request):
    """Retourne le nombre total de messages non lus pour l'utilisateur connecté."""
    profile = ensure_profile_for_user(request.user)
    count = Message.objects.filter(
        conversation__participants=profile,
    ).exclude(
        lu_par=profile,
    ).exclude(
        expediteur=profile,
    ).count()
    return JsonResponse({'non_lus': count})


@login_required
@require_GET
def api_notifications_list(request):
    """Retourne la liste des messages non lus (notifications)."""
    profile = ensure_profile_for_user(request.user)
    messages_qs = Message.objects.filter(
        conversation__participants=profile,
    ).exclude(
        lu_par=profile,
    ).exclude(
        expediteur=profile,
    ).select_related('expediteur__user', 'conversation').order_by('-date_envoi')[:20]

    notifications = []
    for msg in messages_qs:
        notifications.append({
            'id': str(msg.id),
            'sender_name': msg.expediteur.user.get_full_name() or msg.expediteur.user.username,
            'sender_username': msg.expediteur.user.username,
            'preview': msg.contenu[:80] + ('…' if len(msg.contenu) > 80 else ''),
            'date': msg.date_envoi.strftime('%d/%m %H:%M'),
            'conversation_id': str(msg.conversation.id),
            'has_attachment': bool(msg.piece_jointe),
        })
    return JsonResponse({'notifications': notifications, 'count': len(notifications)})


@login_required
@require_POST
def api_marquer_tout_lu(request):
    """Marque tous les messages non lus comme lus pour l'utilisateur connecté."""
    profile = ensure_profile_for_user(request.user)
    messages_qs = Message.objects.filter(
        conversation__participants=profile,
    ).exclude(
        lu_par=profile,
    ).exclude(
        expediteur=profile,
    )
    for msg in messages_qs:
        msg.lu_par.add(profile)
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f"inbox_{profile.id}",
        build_unread_count_event_v1(0),
    )
    return JsonResponse({'cleared': True})


@login_required
@require_POST
@rate_limit("voice", get_config=lambda: getattr(settings, "VOICE_RATE_LIMIT", {"max_requests": 5, "window_seconds": 60}))
def api_voice_command(request):
    """Interprète une commande vocale transcrite et retourne l'action à exécuter."""
    try:
        profile = request.user.profile
    except Profile.DoesNotExist:
        profile = Profile.objects.create(user=request.user)
    raw_text = request.POST.get('text', '').strip()
    text = raw_text.lower()
    if not text:
        return JsonResponse({'action': 'speak', 'message': "Je n'ai pas compris. Pouvez-vous répéter ?"})

    # Contexte écran (optionnel) : envoyé par la modale pour le remplissage vocal.
    import json as _json
    try:
        screen_ctx = _json.loads(request.POST.get('context') or '{}')
    except (ValueError, TypeError):
        screen_ctx = {}

    # --- Intent matching (rules-based MVP) ---
    def redirect_action(url_name, msg, kwargs=None):
        return JsonResponse({'action': 'redirect', 'redirect': reverse(url_name, kwargs=kwargs or {}), 'message': msg})

    def speak_action(msg):
        return JsonResponse({'action': 'speak', 'message': msg})

    def trigger_action(trigger, msg):
        return JsonResponse({'action': 'trigger', 'trigger': trigger, 'message': msg})

    # 1. Messages / Messagerie
    if any(k in text for k in ('message', 'messagerie', 'mail', 'email', 'sms', 'notification', 'non lu')):
        if any(k in text for k in ('combien', 'nombre', 'count', 'total', 'combien de', 'non lu')):
            count = Message.objects.filter(
                conversation__participants=profile,
            ).exclude(
                lu_par=profile,
            ).exclude(
                expediteur=profile,
            ).count()
            if count > 0:
                return speak_action(f"Vous avez {count} message{'s' if count > 1 else ''} non lu{'s' if count > 1 else ''}.")
            return speak_action("Vous n'avez aucun message non lu.")
        if any(k in text for k in ('envoie', 'envoyer', 'écrire', 'écris', 'envoie à', 'message à')):
            return redirect_action('nouvelle_conversation', "Ouverture d'une nouvelle conversation.")
        return redirect_action('derniere_conversation', "Ouverture de la messagerie.")

    # 2. Dashboard / Accueil
    if any(k in text for k in ('dashboard', 'accueil', 'tableau de bord', 'home', 'principal')):
        return redirect_action('dashboard', "Retour au tableau de bord.")

    # 3. Projets
    if any(k in text for k in ('projet', 'projets', 'mes projets', 'annonces')):
        if any(k in text for k in ('créer', 'crée', 'nouveau', 'nouvelle', 'ajouter', 'ajoute')):
            return redirect_action('creer_projet', "Création d'un nouveau projet.")
        return redirect_action('liste_projets', "Voici la liste de vos projets.")

    # 4. Fermes
    if any(k in text for k in ('ferme', 'fermes', 'exploitation', 'champ')):
        return redirect_action('liste_fermes', "Voici la liste de vos fermes.")

    # 5. Tâches
    if any(k in text for k in ('tâche', 'taches', 'todo', 'liste de tâches', 'travail à faire')):
        return redirect_action('taches_liste', "Voici la liste de vos tâches.")

    # 6. Semis
    if any(k in text for k in ('semi', 'semis', 'plantation', 'graine')):
        return redirect_action('liste_semis', "Voici la liste de vos semis.")

    # 7. Profil
    if any(k in text for k in ('profil', 'mon compte', 'mon profil', 'paramètres', 'réglages')):
        return redirect_action('profil', "Ouverture de votre profil.")

    # 8. Guide / Aide
    if any(k in text for k in ('aide', 'guide', 'comment faire', 'besoin d\'aide', 'tutorial')):
        return trigger_action('openGuide', "Ouverture du guide utilisateur.")

    # 9. Déconnexion
    if any(k in text for k in ('déconnexion', 'déconnecte', 'logout', 'quitte', 'quitter')):
        return trigger_action('logout', "Déconnexion en cours.")

    # 10. Recherche
    if any(k in text for k in ('recherche', 'chercher', 'trouve', 'cherche')):
        q = text
        for k in ('recherche', 'chercher', 'trouve', 'cherche'):
            q = q.replace(k, '')
        q = q.strip()
        if q:
            return redirect_action('recherche', f"Recherche de {q}.", kwargs={'q': q})

    # 11. Slot-filling : dictée vocale dans un champ de formulaire.
    # Si aucune commande connue ne matche ET qu'on est sur un formulaire avec un
    # champ cible (focalisé ou premier vide), on traite la parole comme sa valeur.
    target = _voice_fill_target(screen_ctx)
    if target:
        return JsonResponse({
            'action': 'fill_field',
            'field_id': target['id'],
            'value': raw_text,
            'message': target.get('next_say') or "C'est noté.",
        })

    # Fallback
    return speak_action("Je n'ai pas compris votre demande. Essayez : ouvre la messagerie, va au dashboard, ou liste mes projets.")


# Types de champs « dictables » à la voix (saisie texte libre).
_VOICE_FILLABLE_TYPES = {'text', 'textarea', 'search', 'tel', 'email', 'number', 'url', 'date'}


def _voice_fill_target(screen_ctx: dict) -> dict | None:
    """
    Détermine le champ à remplir à partir du contexte écran :
    le champ focalisé s'il est dictable, sinon le premier champ visible vide.
    Retourne {'id', 'next_say'} ou None si aucun formulaire exploitable.
    """
    fields = [f for f in (screen_ctx.get('fields') or []) if f.get('id')]
    if not fields:
        return None

    def dictable(f):
        return (f.get('type') or 'text') in _VOICE_FILLABLE_TYPES

    focused_id = screen_ctx.get('focused_id')
    chosen = next((f for f in fields if f['id'] == focused_id and dictable(f)), None)
    if chosen is None:
        chosen = next((f for f in fields if dictable(f) and not f.get('filled')), None)
    if chosen is None:
        return None

    # Question pour le prochain champ vide (guidage slot-filling).
    idx = fields.index(chosen)
    nxt = next((f for f in fields[idx + 1:] if dictable(f) and not f.get('filled')), None)
    next_say = f"Quel est {nxt['label']} ?" if nxt and nxt.get('label') else "C'est noté."
    return {'id': chosen['id'], 'next_say': next_say}


@login_required
@require_POST
def toggle_reaction(request, message_id):
    """Toggle une réaction emoji sur un message."""
    profile = ensure_profile_for_user(request.user)
    emoji = request.POST.get('emoji', '').strip()
    if not emoji:
        return JsonResponse({'error': 'Emoji requis'}, status=400)

    message = get_object_or_404(
        Message.objects.filter(conversation__participants=profile),
        id=message_id,
    )
    existing = MessageReaction.objects.filter(message=message, utilisateur=profile, emoji=emoji).first()
    if existing:
        existing.delete()
        action = 'removed'
    else:
        MessageReaction.objects.create(message=message, utilisateur=profile, emoji=emoji)
        action = 'added'

    # Récapitulatif des réactions groupées
    reactions = {}
    for r in message.reactions.values('emoji').annotate(count=Count('id')):
        reactions[r['emoji']] = r['count']

    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f"conversation_{str(message.conversation_id)}",
        build_reaction_updated_event_v1(message.id, message.conversation_id, reactions),
    )

    return JsonResponse({'action': action, 'reactions': reactions, 'message_id': str(message.id)})


@login_required
@require_GET
def drawer_inbox_fragment(request):
    """Render the inbox list as a bare HTML fragment for injection into the
    desktop messagerie drawer. Same data as `messagerie_inbox` but returns the
    `_inbox_list.html` partial only (no base layout)."""
    profile = ensure_profile_for_user(request.user)

    unread_rows = (
        Message.objects.filter(conversation__participants=profile)
        .exclude(expediteur=profile)
        .exclude(lu_par=profile)
        .values('conversation_id')
        .annotate(nb=Count('id'))
    )
    unread_by_conv = {str(r['conversation_id']): r['nb'] for r in unread_rows}

    last_msg_subquery = (
        Message.objects.filter(conversation_id=OuterRef('pk'))
        .order_by('-date_envoi')
        .values('id')[:1]
    )

    conv_qs = (
        Conversation.objects.filter(participants=profile)
        .annotate(last_message_pk=Subquery(last_msg_subquery))
        .order_by('-dernier_message')
        .prefetch_related(
            Prefetch('participants', queryset=Profile.objects.select_related('user'))
        )
    )

    conversations = list(conv_qs)
    conv_ids = [c.last_message_pk for c in conversations if c.last_message_pk]
    last_by_id = {}
    if conv_ids:
        last_by_id = {
            m.id: m
            for m in Message.objects.filter(pk__in=conv_ids).select_related('expediteur__user')
        }

    conv_data = []
    online_threshold = timezone.now() - timedelta(minutes=5)
    for conv in conversations:
        dernier = last_by_id.get(conv.last_message_pk) if conv.last_message_pk else None
        non_lus = unread_by_conv.get(str(conv.id), 0)
        autres = [p for p in conv.participants.all() if p.id != profile.id]
        if conv.sujet:
            titre = conv.sujet
        elif len(autres) == 1:
            titre = autres[0].user.username
        else:
            titre = f"Groupe ({len(autres) + 1})"
        avatar_source = titre.strip() or "C"
        avatar_initial = avatar_source[0].upper()
        is_online = bool(dernier and dernier.date_envoi >= online_threshold)
        conv_data.append({
            'conv': conv,
            'titre': titre,
            'autres': autres,
            'dernier': dernier,
            'non_lus': non_lus,
            'avatar_initial': avatar_initial,
            'is_online': is_online,
        })

    return render(request, 'messagerie/_inbox_list.html', {
        'conv_data': conv_data,
        'profile': profile,
    })


@login_required
@require_GET
def drawer_conversation_fragment(request, conversation_id):
    """Render a single conversation view as a bare HTML fragment for the drawer.
    Returns the `_conversation_view.html` partial only. Marks incoming messages
    as read on open (same as `conversation_detail` GET)."""
    profile = ensure_profile_for_user(request.user)

    conversation = get_object_or_404(
        Conversation.objects.prefetch_related(
            Prefetch(
                'participants',
                queryset=Profile.objects.select_related('user'),
            ),
            Prefetch(
                'participations',
                ParticipationConversation.objects.select_related('profile'),
            ),
        ),
        id=conversation_id,
        participants=profile,
    )

    _messagerie_mark_incoming_read(conversation, profile)

    messages_list, has_older_messages, oldest_loaded_message_id = (
        _messagerie_conversation_tail(conversation, MESSAGERIE_MESSAGES_INITIAL)
    )

    autres = [p for p in conversation.participants.all() if p.id != profile.id]
    titre = conversation.sujet or (autres[0].user.username if autres else 'Conversation')

    return render(request, 'messagerie/_conversation_view.html', {
        'conversation': conversation,
        'messages_list': messages_list,
        'titre': titre,
        'autres': autres,
        'profile': profile,
        'is_mini': False,
        'drawer': True,
        'has_older_messages': has_older_messages,
        'oldest_loaded_message_id': oldest_loaded_message_id,
    })


# ─── Bento Grid HTMX Partials ───────────────────────────────────────────────────────────

@login_required
@require_GET
@vary_on_headers("HX-Request")
def dashboard_partial_kpis(request):
    """HTMX partial — résumé financier (recettes, dépenses, bénéfice, ROI)."""
    utilisateur = request.user.profile
    ferme_id = (request.GET.get('ferme') or '').strip()
    projets_qs = projets_accessibles_qs(utilisateur)
    if ferme_id:
        projets_qs = projets_qs.filter(ferme_id=ferme_id)

    can_view = peut_voir_investissements_any(utilisateur)

    kpis = {
        'total_recettes': Decimal('0'),
        'total_couts': Decimal('0'),
        'benefice_net': Decimal('0'),
        'roi_pct': None,
    }

    if can_view:
        # Agrégat global en 3 requêtes SQL fixes (évite le N+1 — voir services.py).
        projet_ids = list(projets_qs.values_list('id', flat=True))
        agg = calculer_kpis_financiers_globaux(projet_ids)
        total_rec = agg['total_recettes']
        total_cout = agg['total_couts']
        benefice = total_rec - total_cout
        roi = round((float(benefice) / float(total_cout)) * 100, 1) if total_cout else None
        kpis = {
            'total_recettes': total_rec,
            'total_couts': total_cout,
            'benefice_net': benefice,
            'roi_pct': roi,
        }

    return render(request, 'projets/partials/_bento_kpis.html', {
        'kpis': kpis,
        'can_view_investissements': can_view,
    })


@login_required
@require_GET
@vary_on_headers("HX-Request")
def dashboard_partial_messages(request):
    """HTMX partial — 5 derniers messages reçus."""
    profile = request.user.profile
    conv_ids = ParticipationConversation.objects.filter(
        participant=profile
    ).values_list('conversation_id', flat=True)

    messages_recents = (
        Message.objects.filter(conversation_id__in=conv_ids)
        .exclude(expediteur=profile)
        .select_related('expediteur__user', 'conversation')
        .order_by('-date_envoi')[:5]
    )

    unread_conv_ids = set(
        ParticipationConversation.objects.filter(
            participant=profile,
            conversation_id__in=conv_ids,
        ).filter(
            Q(last_read_at__isnull=True) |
            Q(last_read_at__lt=Subquery(
                Message.objects.filter(
                    conversation_id=OuterRef('conversation_id')
                ).order_by('-date_envoi').values('date_envoi')[:1]
            ))
        ).values_list('conversation_id', flat=True)
    )

    msgs_with_status = []
    for msg in messages_recents:
        msgs_with_status.append({
            'expediteur': msg.expediteur,
            'contenu': msg.contenu,
            'date_envoi': msg.date_envoi,
            'non_lu': msg.conversation_id in unread_conv_ids,
        })

    return render(request, 'projets/partials/_bento_messages.html', {
        'messages_recents': msgs_with_status,
    })


@login_required
@require_GET
@vary_on_headers("HX-Request")
def dashboard_partial_alertes(request):
    """HTMX partial — tâches en retard + projets en pause."""
    utilisateur = request.user.profile
    ferme_id = (request.GET.get('ferme') or '').strip()

    taches_qs = Tache.objects.filter(
        Q(ferme__proprietaire=utilisateur) | Q(ferme__membres__utilisateur=utilisateur)
    ).distinct().select_related('ferme')
    if ferme_id:
        taches_qs = taches_qs.filter(ferme_id=ferme_id)
    taches_retard = [
        t for t in taches_qs.filter(
            statut__in=('a_faire', 'en_cours'),
            date_echeance__lt=timezone.now().date(),
        ).order_by('date_echeance')[:5]
    ]

    projets_qs = projets_accessibles_qs(utilisateur).filter(statut='en_pause').select_related('ferme')
    if ferme_id:
        projets_qs = projets_qs.filter(ferme_id=ferme_id)
    projets_en_pause = list(projets_qs.order_by('-date_lancement')[:5])

    return render(request, 'projets/partials/_bento_alertes.html', {
        'taches_retard': taches_retard,
        'projets_en_pause': projets_en_pause,
    })


# ─── Soil Ledger read-only view ───────────────────────────────────────────────────────

@login_required
@require_GET
def historique_sol_ferme(request, ferme_id):
    """Vue lecture seule : historique des analyses de sol d'une ferme + suggestion semis."""
    ferme = get_object_or_404(Ferme, id=ferme_id)
    profile = request.user.profile
    is_proprietaire = ferme.proprietaire == profile
    is_membre = ferme.membres.filter(utilisateur=profile).exists()
    if not is_proprietaire and not is_membre:
        messages.error(request, "Vous n'avez pas accès à cette ferme.")
        return redirect('liste_fermes')

    historiques = (
        HistoriqueSol.objects.filter(ferme=ferme)
        .select_related('culture_precedente')
        .order_by('-date_mesure')
    )
    suggestion = suggerer_semis_saison_suivante(ferme_id)
    return render(request, 'fermes/historique_sol.html', {
        'ferme': ferme,
        'historiques': historiques,
        'suggestion': suggestion,
        'is_proprietaire': is_proprietaire,
    })


@login_required
def performance(request):
    """Vue Performance - Redirige vers le dashboard unifié avec l'onglet performance."""
    url = reverse('dashboard') + "?tab=performance"
    if request.GET.get('ferme'):
        url += f"&ferme={request.GET.get('ferme')}"
    return redirect(url)


@login_required
def activites(request):
    """Vue Activités - Redirige vers le dashboard unifié avec l'onglet activités."""
    url = reverse('dashboard') + "?tab=activities"
    if request.GET.get('ferme'):
        url += f"&ferme={request.GET.get('ferme')}"
    return redirect(url)


@login_required
@require_POST
def api_creer_produit(request):
    """Crée un ProduitAgricole à la volée depuis le formulaire de projet."""
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"ok": False, "error": "Données invalides."}, status=400)

    nom = (data.get("nom") or "").strip()
    if not nom:
        return JsonResponse({"ok": False, "error": "Le nom est obligatoire."}, status=400)
    if len(nom) > 100:
        return JsonResponse({"ok": False, "error": "Le nom ne doit pas dépasser 100 caractères."}, status=400)

    saison = (data.get("saison") or "").strip() or None
    description = (data.get("description") or "").strip() or None

    try:
        produit, created = ProduitAgricole.objects.get_or_create(
            nom__iexact=nom,
            defaults={
                "nom": nom,
                "saison": saison,
                "description": description,
            },
        )
    except (IntegrityError, ValidationError):
        return JsonResponse({"ok": False, "error": f"Le produit « {nom} » existe déjà."}, status=409)

    return JsonResponse({
        "ok": True,
        "created": created,
        "produit": {
            "id": str(produit.id),
            "nom": produit.nom,
            "saison": produit.saison or "",
            "rendement_moyen": str(produit.rendement_moyen) if produit.rendement_moyen else "",
        },
    }, status=201 if created else 200)
