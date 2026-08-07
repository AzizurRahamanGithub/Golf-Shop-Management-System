from .models import Booking, Payment

from .serializers import BookingSerializer, BookingHistorySerializer, BookingValidationSerializer
from apps.cart.models import Cart
from apps.core.response import failure_response, success_response
from apps.core.pagination import CustomPagination
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from django.shortcuts import get_object_or_404
from django.conf import settings
import stripe
import logging
from decimal import Decimal
from .models import Booking, Shop
from django.db.models import Q
# --- Setup ---
logger = logging.getLogger(__name__)
stripe.api_key = settings.STRIPE_SECRET_KEY


# =====================================================
# 1️⃣  Create Payment Intent API
# =====================================================
class CreatePaymentIntentView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        try:
            shop_ids = []
            shops_val = request.data.get("shops")
            if isinstance(shops_val, list):
                shop_ids.extend([int(x) for x in shops_val if x])
            shop_val = request.data.get("shop")
            if shop_val:
                try:
                    shop_ids.append(int(shop_val))
                except (ValueError, TypeError):
                    pass
            shop_ids = list(set(shop_ids))

            package_ids = []
            packages_val = request.data.get("packages")
            if isinstance(packages_val, list):
                package_ids.extend([int(x) for x in packages_val if x])
            package_val = request.data.get("package")
            if package_val:
                try:
                    package_ids.append(int(package_val))
                except (ValueError, TypeError):
                    pass
            package_ids = list(set(package_ids))

            if not shop_ids and not package_ids:
                return failure_response("At least one shop or package must be selected.", {}, status.HTTP_400_BAD_REQUEST)

            # Secure total price calculation using database
            total_price = Decimal('0.00')
            if shop_ids:
                shops_qs = Shop.objects.filter(id__in=shop_ids)
                total_price += sum(shop.price for shop in shops_qs)
            if package_ids:
                packages_qs = Package.objects.filter(id__in=package_ids)
                total_price += sum(package.price for package in packages_qs)

            tax = (total_price * Decimal('0.05')).quantize(Decimal('0.01'))

            coupon_code = request.data.get("coupon_code", "").strip()
            discount_amount = Decimal('0.00')
            if coupon_code:
                try:
                    from apps.coupon.models import Coupon
                    coupon = Coupon.objects.get(code__iexact=coupon_code, is_active=True)
                    if not coupon.is_expired() and coupon.remaining_uses() > 0:
                        if coupon.discount_type == 'percentage':
                            discount_amount = (total_price * (coupon.discount_value / Decimal('100'))).quantize(Decimal('0.01'))
                        elif coupon.discount_type == 'fixed':
                            discount_amount = Decimal(coupon.discount_value).quantize(Decimal('0.01'))
                except Exception:
                    pass

            if discount_amount > total_price:
                discount_amount = total_price

            final_total = (total_price + tax - discount_amount).quantize(Decimal('0.01'))
            amount = int(final_total * 100)  # convert to cents

            # ✅ Create PaymentIntent
            metadata = {}
            if request.user and request.user.is_authenticated:
                metadata["user_id"] = request.user.id
            elif request.session and request.session.session_key:
                metadata["session_key"] = request.session.session_key

            intent = stripe.PaymentIntent.create(
                amount=amount,
                currency="usd",
                payment_method_types=["card"],
                metadata=metadata,
            )

            return success_response(
                "Payment intent created successfully.",
                {"client_secret": intent.client_secret, "payment_intent_id": intent.id},
                status.HTTP_200_OK
            )

        except stripe.StripeError as e:
            logger.error(f"Stripe error: {str(e)}")
            return failure_response(f"Payment error: {e.user_message}", {}, status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Unexpected error: {str(e)}")
            return failure_response("Unexpected server error.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)


# =====================================================
# 2️⃣  Confirm Booking After Payment
# =====================================================

class BookingValidationView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        try:
            # Initialize the serializer with request data directly
            serializer = BookingValidationSerializer(
                data=request.data,
                context={'request': request}
            )

            # Step 1: Perform validation
            if serializer.is_valid():
                validated_data = serializer.validated_data
                return success_response(
                    message="Booking fields validated successfully.",
                    data={
                        "start_date": validated_data["start_date"],
                        "end_date": validated_data["end_date"],
                        "start_time": validated_data["start_time"],
                        "end_time": validated_data["end_time"]
                    },
                    status=status.HTTP_200_OK
                )

            # If validation fails, return the error response
            return failure_response(
                message="Invalid data provided.",
                error=serializer.errors,
                status=status.HTTP_400_BAD_REQUEST
            )

        except Exception as e:
            logger.error(f"Error in validating booking fields: {str(e)}")
            return failure_response(
                message="Unexpected error occurred.",
                error=str(e),
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
            
            
            
class ConfirmBookingView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        try:
            payment_intent_id = request.data.get("payment_intent_id")
            if not payment_intent_id:
                return failure_response("PaymentIntent ID is required.", {}, status.HTTP_400_BAD_REQUEST)

            # Retrieve PaymentIntent from Stripe
            intent = stripe.PaymentIntent.retrieve(payment_intent_id)

            if intent.status != "succeeded":
                return failure_response(
                    f"Payment not completed. Status: {intent.status}",
                    {"status": intent.status},
                    status.HTTP_400_BAD_REQUEST
                )

            # ✅ Create Booking directly using request data
            serializer = BookingSerializer(
                data=request.data,
                context={'request': request}
            )

            if serializer.is_valid():
                booking_user = request.user if request.user.is_authenticated else None
                booking = serializer.save(
                    user=booking_user,
                    payment_id=payment_intent_id
                )

                # ✅ Record Payment
                Payment.objects.create(
                    booking=booking,
                    payment_id=payment_intent_id,
                    amount=booking.final_total,
                    status='completed',
                    method='card'
                )

                return success_response(
                    "Booking created successfully and payment confirmed.",
                    serializer.data,
                    status.HTTP_201_CREATED
                )

            return failure_response("Invalid data provided", serializer.errors, status.HTTP_400_BAD_REQUEST)

        except stripe.StripeError as e:
            logger.error(f"Stripe API error: {str(e)}")
            return failure_response(f"Payment error: {e.user_message}", {}, status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Booking creation error: {str(e)}")
            return failure_response("Unexpected error occurred.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)


# =====================================================
# 3️⃣  Booking List (User’s Bookings)
# =====================================================
class BookingView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            bookings = Booking.objects.filter(user=request.user).order_by('-created_at')
            paginator = CustomPagination()
            paginated_bookings = paginator.paginate_queryset(bookings, request, view=self)
            serializer = BookingSerializer(paginated_bookings, many=True, context={'request': request})

            return success_response("Bookings retrieved successfully.", serializer.data, status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"Bookings list error: {str(e)}")
            return failure_response("An error occurred while retrieving bookings.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)


# =====================================================
# 4️⃣  Booking Detail (Single Booking)
# =====================================================
class BookingDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, booking_id):
        try:
            booking = get_object_or_404(Booking, id=booking_id, user=request.user)
            serializer = BookingSerializer(booking, context={'request': request})
            return success_response("Booking retrieved successfully.", serializer.data, status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"Booking detail error: {str(e)}")
            return failure_response("An error occurred while retrieving the booking.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)


# =====================================================
# 5️⃣  Booking History
# =====================================================
class BookingHistoryView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        try:
            # Get all bookings for the authenticated user, ordered by creation date
            bookings = Booking.objects.filter(user=request.user).order_by('-created_at')
            
            # Serialize the bookings using BookingHistorySerializer
            serializer = BookingHistorySerializer(bookings, many=True, context={'request': request})
            
            # Return the successful response with serialized data
            return success_response(
                message="Booking history retrieved successfully.",
                data=serializer.data,
                status=status.HTTP_200_OK
            )

        except Exception as e:
            logger.error(f"Booking history error: {str(e)}")
            return failure_response(
                message="An error occurred while fetching booking history.",
                error=str(e),
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )



class BookingDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, booking_id):
        try:
            # Retrieve the booking with the provided booking_id for the authenticated user
            booking = Booking.objects.filter(id=booking_id, user=request.user).first()
            
            # If no booking is found, return a failure response
            if not booking:
                return failure_response(
                    message="Booking not found.",
                    error="The requested booking does not exist.",
                    status=status.HTTP_404_NOT_FOUND
                )

            # Serialize the booking details using BookingHistorySerializer
            serializer = BookingHistorySerializer(booking, context={'request': request})
            
            # Return the successful response with serialized data for the specific booking
            return success_response(
                message="Booking details retrieved successfully.",
                data=serializer.data,
                status=status.HTTP_200_OK
            )

        except Exception as e:
            logger.error(f"Booking detail error: {str(e)}")
            return failure_response(
                message="An error occurred while fetching booking details.",
                error=str(e),
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )




# from .models import Booking
# from .serializers import BookingSerializer
# from ..core.crud import DynamicModelViewSet
# from ..core.pagination import CustomPagination
# from ..core.permissions import IsAdminRole
# from ..core.publicApi import BasePublicAPIView
# from django.conf import settings
# import stripe


# from rest_framework import permissions, status
# from rest_framework.response import Response
# from rest_framework.views import APIView
# from django.shortcuts import get_object_or_404
# from .models import Booking, Payment
# from .serializers import  BookingSerializer, BookingHistorySerializer
# from apps.core.response import failure_response, success_response
# from apps.cart.models import Cart


# import logging

# # Set up logging for error handling
# logger = logging.getLogger(__name__)
# stripe.api_key = settings.STRIPE_SECRET_KEY  


# class CreatePaymentIntentView(APIView):
#     def post(self, request):
#         try:
#             cart = Cart.objects.filter(user=request.user).order_by('-created_at').first()
#             if not cart:
#                 return failure_response("Cart does not exist.", {}, status.HTTP_400_BAD_REQUEST)

#             if not cart.items.exists():
#                 return failure_response("Cart is empty.", {}, status.HTTP_400_BAD_REQUEST)

#             # Calculate total price
#             total_price = sum(item.total_price() for item in cart.items.all())
#             amount = int(total_price * 100)  # convert to cents

#             # ✅ Create PaymentIntent (do NOT confirm here)
#             intent = stripe.PaymentIntent.create(
#                 amount=amount,
#                 currency="usd",
#                 automatic_payment_methods={"enabled": True},
#                 metadata={"user_id": request.user.id},
#             )

#             return success_response(
#                 "Payment intent created successfully.",
#                 {"client_secret": intent.client_secret, "payment_intent_id": intent.id},
#                 status.HTTP_200_OK
#             )

#         except stripe.StripeError as e:
#             logger.error(f"Stripe error: {str(e)}")
#             return failure_response(f"Payment error: {e.user_message}", {}, status.HTTP_400_BAD_REQUEST)
#         except Exception as e:
#             logger.error(f"Unexpected error: {str(e)}")
#             return failure_response("Unexpected server error.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)


# class BookingView(APIView):
#     permission_classes = [permissions.IsAuthenticated]

#     def post(self, request):
#         try:
#             cart = Cart.objects.filter(user=request.user).order_by('-created_at').first()
#             if not cart:
#                 return failure_response("Cart does not exist.", {}, status.HTTP_400_BAD_REQUEST)

#             if not cart.items.exists():
#                 return failure_response("Cart is empty.", {}, status.HTTP_400_BAD_REQUEST)

#             pm_id = request.data.get("pm_id")
#             if not pm_id:
#                 return failure_response("Payment method ID (pm_id) is required.", {}, status.HTTP_400_BAD_REQUEST)

#             # Calculate total amount from cart
#             total_price = sum(item.total_price() for item in cart.items.all())
#             amount = int(total_price * 100)  # Stripe uses cents

#             # Create and confirm payment intent
#             try:
#                 intent = stripe.PaymentIntent.create(
#                     amount=amount,
#                     currency="usd",
#                     payment_method=pm_id,
#                     payment_method_types=["card"],  
#                     confirmation_method="manual",
#                     confirm=True,
#                 )


#             except stripe.StripeError as e:
#                 logger.error(f"Stripe API error: {str(e)}")
#                 return failure_response(f"Payment error: {e.user_message if hasattr(e, 'user_message') else str(e)}", {}, status.HTTP_400_BAD_REQUEST)
#             except Exception as e:
#                 logger.error(f"Unexpected error with Stripe: {str(e)}")
#                 return failure_response("Unexpected payment error occurred.", str(e), status.HTTP_500_INTERNAL_SERVER_ERROR)

#             # ✅ Check payment status
#             if intent.status not in ["succeeded", "requires_capture"]:
#                 return failure_response(
#                     f"Payment not completed. Status: {intent.status}",
#                     {"status": intent.status},
#                     status.HTTP_400_BAD_REQUEST,
#                 )

#             # ✅ Create booking record
#             serializer = BookingSerializer(
#                 data=request.data,
#                 context={'request': request, 'cart': cart}
#             )

#             if serializer.is_valid():
#                 booking = serializer.save(
#                     user=request.user,
#                     payment_id=intent.id  # store Stripe PaymentIntent ID
#                 )
                
#                 # ✅ Create Payment record automatically
#                 Payment.objects.create(
#                     booking=booking,
#                     payment_id=intent.id,
#                     amount=booking.final_total,
#                     status='completed',
#                     method='card'
#                 )

#                 # clear cart items after successful booking
#                 cart.items.all().delete()

#                 return success_response(
#                     "Booking created successfully and payment completed.",
#                     serializer.data,
#                     status.HTTP_201_CREATED
#                 )

#             return failure_response(
#                 "Invalid data provided",
#                 serializer.errors,
#                 status.HTTP_400_BAD_REQUEST
#             )

#         except Exception as e:
#             logger.error(f"Booking creation error: {str(e)}")
#             return failure_response(
#                 "An unexpected error occurred.",
#                 str(e),
#                 status.HTTP_500_INTERNAL_SERVER_ERROR
#             )
            
            
            
#     def get(self, request):
#         try:
#             # Get all bookings for the current user
#             bookings = Booking.objects.filter(user=request.user).order_by('-created_at')
            
#             # Pagination (optional)
#             paginator = CustomPagination()
#             paginated_bookings = paginator.paginate_queryset(bookings, request, view=self)
            
#             serializer = BookingSerializer(paginated_bookings, many=True, context={'request': request})
            
#             return success_response(
#                 "Bookings retrieved successfully.",
#                   serializer.data,
#                 status.HTTP_200_OK
#             )

#         except Exception as e:
#             logger.error(f"Bookings list error: {str(e)}")
#             return failure_response(
#                 "An error occurred while retrieving bookings.",
#                 str(e),
#                 status.HTTP_500_INTERNAL_SERVER_ERROR
#             )
            
            
            
# class BookingDetailView(APIView):
#     permission_classes = [permissions.IsAuthenticated]

#     def get(self, request, booking_id):
#         try:
#             # Get specific booking for the current user
#             booking = get_object_or_404(Booking, id=booking_id, user=request.user)
            
#             serializer = BookingSerializer(booking, context={'request': request})
            
#             return success_response(
#                 "Booking retrieved successfully.",
#                 serializer.data,
#                 status.HTTP_200_OK
#             )

#         except Exception as e:
#             logger.error(f"Booking detail error: {str(e)}")
#             return failure_response(
#                 "An error occurred while retrieving the booking.",
#                 str(e),
#                 status.HTTP_500_INTERNAL_SERVER_ERROR
#             )            
            
            
# class BookingHistoryView(APIView):
#     permission_classes = [permissions.IsAuthenticated]

#     def get(self, request):
#         try:
#             bookings = Booking.objects.filter(user=request.user).order_by('-created_at')
#             serializer = BookingHistorySerializer(bookings, many=True, context={'request': request})
#             return success_response(
#                 "Booking history retrieved successfully.",
#                 serializer.data,
#                 status.HTTP_200_OK
#             )
#         except Exception as e:
#             logger.error(f"Booking history error: {str(e)}")
#             return failure_response(
#                 "An error occurred while fetching booking history.",
#                 str(e),
#                 status.HTTP_500_INTERNAL_SERVER_ERROR
#             )            